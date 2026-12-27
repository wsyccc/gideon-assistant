# -*- coding: utf-8 -*-
"""External repo registry and dispatch adaptation (doc: docs/design/ext-repo-dispatch.md).

The account pool `model_accounts`, the local model `local_llm` and the public repo `agent-dev-harness` are not in Gideon, but once dev-harness is dormant their
development belongs to Gideon's dispatcher: an item whose `expert` is the expert of a repo in `config/extrepos.toml` → dispatch makes a worktree next to **that repo's clone**
and starts a session (each repo's own AGENTS.md / REVIEW_GUIDE.md / `.claude/settings.json` hooks / githooks/pre-push are its source of truth, not copied).

This module holds only pure data and pure functions (no dispatch state): registry loading, repo contract, expert card / prompt, external-repo criteria of `backlog done`.
The worktree / session is created in `dispatch.py` (branching on `for_item`); no per-repo-name ifs here.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import config as C
from .backlogdedup import MERGE_HEAD, prompt_log

REGISTRY = "extrepos.toml"
#: missing any of these refuses the dispatch (discipline comes from AGENTS.md / REVIEW_GUIDE.md; `.claude/settings.json` mounts the read / bash gates, `githooks/pre-push` is the push gate --
#: without them an unattended session lacks the repo's gates; a non-empty `contract_pending` lets it through)
CONTRACT_DISPATCH = ("AGENTS.md", "REVIEW_GUIDE.md", ".claude/settings.json", "githooks/pre-push")
#: the full set a repo should have (missing → reported, not refused): the worktree environment script
CONTRACT_REST = ("devtools/setup-dev",)
EXTERNAL_MODE = "external"          # mode of external-repo experts in config/experts.toml
SETUP_TIMEOUT_S = 900               # devtools/setup-dev creates .venv + installs deps (needs network the first time)
GIT_TIMEOUT_S = 60
RECENT_S = 1800                     # an old dev-harness worktree whose HEAD moved this recently = still running


class ExtRepoError(ValueError):
    """Registry unreadable / wrong shape."""


@dataclass(frozen=True)
class ExtRepo:
    id: str                 # repo name (= remote repo name; branch / worktree still named by item id, as in Gideon)
    expert: str             # an item with this expert is dispatched to this repo (`gideon-*`, experts.toml mode=external)
    host: str               # host of the main clone (= dispatcher host, machines.toml)
    checkout: str           # main clone path (`~/…`)
    remote: str             # normalised remote `github.com/<owner>/<repo>`
    package: str
    package_root: str
    public: bool
    contract_pending: str
    legacy_prefix: str      # worktree directory name prefix of the old dev-harness dispatcher (in-flight check during transition; empty = none)
    what: str
    main_note: str
    guide_note: str
    push_note: str
    report_note: str
    release_note: str


_FIELDS = ("id", "expert", "host", "checkout", "remote", "package", "package_root", "public", "contract_pending",
           "legacy_prefix", "what",
           "main_note", "guide_note", "push_note", "report_note", "release_note")


def load(d: Path | None = None) -> tuple[ExtRepo, ...]:
    p = (d or C.config_dir()) / REGISTRY
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8")).get("repo", [])
    except FileNotFoundError:
        return ()
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ExtRepoError(f"cannot read {REGISTRY}: {e}") from e
    if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
        raise ExtRepoError(f"[[repo]] in {REGISTRY} has the wrong shape (expected an array of tables)")
    out: list[ExtRepo] = []
    for i, r in enumerate(raw):
        r = {("expert" if k == "agent" else k): v for k, v in r.items()}      # key agent (not expert, see the registry header) → field expert
        miss = [f for f in _FIELDS if f not in r]
        if miss:
            raise ExtRepoError(f"{REGISTRY} entry {i + 1} is missing fields: {', '.join(miss)}")
        extra = sorted(set(r) - set(_FIELDS))
        if extra:
            raise ExtRepoError(f"{REGISTRY} entry {i + 1} has unknown fields: {', '.join(extra)}")
        bad = [f for f in _FIELDS if not isinstance(r[f], bool if f == "public" else str)]
        if bad:
            raise ExtRepoError(f"{REGISTRY} {r.get('id', i + 1)} has wrong field types: {', '.join(bad)}")
        out.append(ExtRepo(**{f: r[f] for f in _FIELDS}))
    ids, experts = [r.id for r in out], [r.expert for r in out]
    if len(set(ids)) != len(ids) or len(set(experts)) != len(experts):
        raise ExtRepoError(f"{REGISTRY}: duplicate id / expert")
    return tuple(out)


def for_expert(expert: str, repos: tuple[ExtRepo, ...] | None = None) -> ExtRepo | None:
    for r in (load() if repos is None else repos):
        if r.expert == expert:
            return r
    return None


def for_item(it, repos: tuple[ExtRepo, ...] | None = None) -> ExtRepo | None:
    """Which external repo this item is dispatched to; not an external-repo item (incl. ops: read-only investigation takes the old path) → None. Unreadable registry → None,
    but `routes_external` still knows it is an external-repo expert's item: `agent_for` dispatches that expert, `unresolved_problem` makes dispatch refuse (⛔ fall back to the Gideon repo)."""
    if getattr(it, "kind", "") == "ops":
        return None
    try:
        return for_expert(it.expert, repos)
    except ExtRepoError:
        return None


def is_external_expert(expert: str) -> bool:
    """This expert has mode=external in experts.toml (independent of extrepos.toml, works with a broken registry). Unreadable expert registry → False (all of Gideon is broken)."""
    try:
        return any(e.id == expert and e.mode == EXTERNAL_MODE for e in C.load_experts())
    except (C.ConfigError, OSError):
        return False


def routes_external(it) -> bool:
    return getattr(it, "kind", "") != "ops" and is_external_expert(it.expert)


APPROVAL_RE = re.compile(r"Alex\s*同意\s*推")
RELEASE_RE = re.compile(r"Alex\s*同意\s*发版")


def approval_problem(it, spec: ExtRepo) -> str:
    """Dispatching a public-repo item needs an existing 「Alex 同意推」 record on the item (a note written by the main session / Alex **before** dispatch; the session hasn't started, so it isn't its own):
    none → refuse (⛔ relying on the prompt's "no push by default" to restrain the model). Non-public repos aren't checked."""
    if not spec.public:
        return ""
    merged = (f"note:{MERGE_HEAD}", f"reopen:{MERGE_HEAD}")            # content merged in by dedup ⛔ counts as authorisation
    if any(APPROVAL_RE.search(t) for e in getattr(it, "log", []) if not (t := str(e.get("text", ""))).startswith(merged)):
        return ""
    return (f"{spec.id} is a public repo: the item needs a 「Alex 同意推」 record before dispatch (`bin/gideon-dev backlog note {it.id} 'Alex 同意推:<scope>'`, "
            "plus 「Alex 同意发版」 for a release); without it no dispatch, ⛔ deleting public content after a push is no fix")


def unresolved_problem(it, repos: tuple[ExtRepo, ...] | None = None) -> str:
    """An external-repo expert's item with no registry entry (missing / extrepos.toml unreadable) → refusal reason; else empty. ⛔ must not fall back to dispatching it as a Gideon item."""
    if not routes_external(it):
        return ""
    try:
        if for_expert(it.expert, repos) is not None:
            return ""
        why = f"{REGISTRY} has no repo entry for {it.expert}"
    except ExtRepoError as e:
        why = str(e)
    return f"{it.expert} is an external-repo expert, but {why}: not dispatched (⛔ no fallback to the Gideon repo)"


def checkout_path(spec: ExtRepo, home: str | None = None) -> Path:
    if spec.checkout.startswith("~/"):
        return Path(home or str(Path.home())) / spec.checkout[2:]
    return Path(spec.checkout)


def marker(spec: ExtRepo) -> str:
    """Marker file identifying the repo (relative to repo root)."""
    return f"{spec.package_root}/{spec.package}/__init__.py" if spec.package_root else f"{spec.package}/__init__.py"


def contract_missing(spec: ExtRepo, root: Path) -> list[str]:
    return [rel for rel in (*CONTRACT_DISPATCH, marker(spec), *CONTRACT_REST) if not (Path(root) / rel).exists()]


def settings_problem(root: Path) -> str:
    """`.claude/settings.json` really mounts the gates: PreToolUse has at least the Write-type and Bash matchers (an empty `{}` shell = no read / bash gate)."""
    import json
    try:
        pre = json.loads((Path(root) / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
        matchers = " ".join(str(h.get("matcher", "")) for h in pre if isinstance(h, dict) and h.get("hooks"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ".claude/settings.json: cannot read hooks.PreToolUse"
    if "Write" not in matchers or "Bash" not in matchers:
        return ".claude/settings.json lacks the Write-type / Bash PreToolUse hooks (read gate / bash gate)"
    return ""


def contract_problem(spec: ExtRepo, root: Path) -> str:
    """Refusal reason (empty = may dispatch): discipline files / repo marker / in-repo hooks missing; non-empty `contract_pending` = not installed yet, let through."""
    if spec.contract_pending:
        return ""
    missing = [rel for rel in (*CONTRACT_DISPATCH, marker(spec)) if not (Path(root) / rel).exists()]
    if missing:
        return f"repo {spec.id} lacks contract files {' / '.join(missing)} (the repo's own discipline applies; without them no dispatch; see {root})"
    if bad := settings_problem(root):
        return f"repo {spec.id}: {bad} (the session would start without the repo's gates, not dispatched)"
    return ""


def inflight_problem(spec: ExtRepo, root: Path, git: Callable[..., tuple[int, str]]) -> str:
    """Only one writer during the transition: a `legacy_prefix*` worktree left by the old dev-harness dispatcher next to the main clone that is dirty / has unpushed commits /
    had HEAD move recently (within `RECENT_S`: session just opened / just pushed, still running) → in flight, refuse. A clean, merged-into-origin/main, long-idle old worktree is residue
    (dev-harness cleans its own), not blocking. The caller must fetch first (a stale local origin/main makes merged work look unpushed). `git` = (root, *args) → (rc, output)."""
    if not spec.legacy_prefix:
        return ""
    rc, out = git(root, "worktree", "list", "--porcelain")
    if rc != 0:
        return f"repo {spec.id}: git worktree list failed, can't tell whether dev-harness has work in flight: {out[:160]}"
    busy: list[str] = []
    for line in out.splitlines():
        if not line.startswith("worktree "):
            continue
        path = Path(line[len("worktree "):].strip())
        if not path.name.startswith(spec.legacy_prefix) or not path.exists():
            continue
        rc, st = git(path, "status", "--porcelain")
        rc2, ahead = git(path, "rev-list", "--count", "origin/main..HEAD")
        rc3, last = git(path, "reflog", "-1", "--date=unix", "--format=%gd", "HEAD")    # last HEAD move (reflog time, not commit time)
        m = re.search(r"\{(\d+)\}", last or "")
        recent = rc3 != 0 or m is None or (time.time() - int(m.group(1))) < RECENT_S
        if rc != 0 or rc2 != 0 or st.strip() or ahead.strip() != "0" or recent:
            busy.append(path.name)
    if busy:
        return (f"repo {spec.id} has in-flight dev-harness worktrees next to it ({', '.join(busy[:3])}{' …' if len(busy) > 3 else ''}): "
                "only one writer during the transition, dispatch after it finishes / is cleaned (after handover empty legacy_prefix in config/extrepos.toml)")
    return ""


def hooks_problem(wt: Path, git: Callable[..., tuple[int, str]]) -> str:
    """Is the worktree's push gate really wired: `core.hooksPath` set, with an executable pre-push in that directory (checked after setup-dev; fail → refuse)."""
    rc, out = git(wt, "config", "--get", "core.hooksPath")
    hp = out.strip() if rc == 0 else ""
    if not hp:
        return "core.hooksPath not set (pre-push gate not wired)"
    pre = (Path(hp) if Path(hp).is_absolute() else Path(wt) / hp) / "pre-push"
    if not pre.is_file() or not os.access(pre, os.X_OK):
        return f"{pre} missing or not executable (push gate not wired)"
    return ""


def setup_problem(wt: Path, *, run: Callable | None = None, python: str | None = None) -> str:
    """After creating a worktree run the repo's own `devtools/setup-dev` (idempotent: create .venv, install deps, check core.hooksPath); failure → the problem text.
    A repo without the script → no problem (`contract_missing` reports it; not a refusal reason)."""
    script = Path(wt) / "devtools" / "setup-dev"
    if not script.exists():
        return ""
    try:
        p = (run or subprocess.run)([python or sys.executable, str(script)], cwd=str(wt), capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=SETUP_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"devtools/setup-dev did not run: {type(e).__name__}: {str(e)[:160]}"
    if p.returncode != 0:
        return f"devtools/setup-dev rc={p.returncode}: {((p.stdout or '') + (p.stderr or '')).strip()[-300:]}"
    return ""


# ---------------------------------------------------------------- expert card / prompt

#: discipline shared by external-repo experts (per-repo differences in the *_note fields of config/extrepos.toml); ⛔ copying dev-harness / Gideon rules over as is
_CARD = """You are **{expert}** -- the implementation expert adding code to the **{repo}** repo ({what}). Gideon's dispatcher sends the work; with dev-harness dormant, development of this repo happens here.
Remote `{remote}`; a dispatched session works in an isolated worktree next to the repo's clone (branch `dispatch/<item id>`, cut from origin/main).

## This repo's own discipline applies
1. **Read in full before touching anything** the repo's `AGENTS.md`, `REVIEW_GUIDE.md` ({guide_note}), the knowledge index `docs/README.md` and the docs of the area you change
   (`devtools/kb which <path>` says which). The repo's read / bash gates are in `.claude/settings.json` and load when the session starts in the worktree; when blocked, read the message and do it the proper way, ⛔ no bypassing.
   "Read in full" = Read without offset / limit, or `cat`; `grep` / `head` / a Read with limit don't count.
2. **Writing code**: judgements go into code, docs only point; behaviour changes update the docs in the same commit; ⛔ no token / API key / credential in output / logs / test snapshots / git.
3. **New pitfalls** go into this repo's knowledge base (`docs/pitfalls/…`, with a test that goes red), regenerate the index the repo's way; ⛔ no Gideon knowledge cards.
4. **Tests**: full run with the worktree's `.venv/bin/python -m pytest -q` (as the repo's AGENTS.md says); prove a new lock by putting the defect back first and seeing it red (`devtools/mutate`). Missing environment → `devtools/setup-dev`.
5. **Commit**: `git add <paths…>` + `git commit -F <message file>`; ⛔ `-a` / `-A`, `--no-verify`, `SKIP_*` / `HUSKY=0` / changing hooksPath are all forbidden. Use the global git identity; no automation identity in the message.
{public_rules}
## Finishing: push main, release as needed
- {push_rule}Whether it was pushed is decided only by `git fetch -q origin && git merge-base --is-ancestor HEAD origin/main` (or `<Gideon>/bin/gideon-dev landed HEAD`), ⛔ never by the push command's exit code.{push_note}
- **Release** (if the task asks, or you changed the shipped `{pkgdir}` and callers need it): add `## X.Y.Z` to `CHANGELOG.md` (what callers must do) + change `__version__` in `{marker}` → push main first, then `vX.Y.Z` (pre-push checks version / CHANGELOG / tag on remote main). {release_note}.
- The delivery report states: {report_note}.

## Boundaries
- **Yours**: all code / tests / docs / releases in the {repo} repo.
- **Not yours**: the Gideon repo and other external repos (caller code, other repos) -- if they need changes, say so in the report, ⛔ no cross-repo edits; real account credentials / logins / service restarts on hosts = Alex.
- Account matters (switching, cooldown, quota, credentials) belong to the pool repo; which provider, model and order is the caller's choice, the pool only picks accounts in the caller's order.
- ⛔ No nested dispatch / sub-agent dispatch; for a review, start a synchronous sub-agent (`"run_in_background": false`) on the diff.
"""

_PUBLIC_RULES = """
## ⛔⛔ Public repo discipline (the repo is PUBLIC: every pushed byte is visible to the world and can't be fully deleted)
None of these may appear in file contents, file names, commit messages or tag names: company names and business terms, colleagues' names / emails, Alex's private information, LAN IPs / host names / local absolute paths,
Lark / Feishu ids, database names, **any credential (including real-looking samples; use obviously fake values)**, backlog ids (`bl-…` / `bk-…`) and dispatch ids, private dev-harness / Gideon knowledge and internal tool names.
Before pushing, read `git log -p origin/main..HEAD` in full for every pushed commit; the repo's own leak gate (`.harness/leakscan.json`) runs in pre-push, but words it doesn't know are on you.
Unsure whether something is company content → treat it as such, keep it out, and list it in the report for Alex to decide. **No push or release without Alex's consent** (the item must state it before pushing / releasing; if not, `backlog block` and ask).
Push only `HEAD:main` and release tags; ⛔ never push `dispatch/*` branches (their names carry item ids).
"""


PUSH_PRIVATE = "**Pushing main is the normal finish**: full tests green → `git push origin HEAD:main` (this repo's pre-push runs the full suite on what is pushed; fix failures until green, then push; if rejected, `git pull --rebase origin main` and push again)."
PUSH_PUBLIC = ("**public repo: not pushed by default**: only when this item's notes / acceptance **explicitly say 「Alex 同意推」** do you `git push origin HEAD:main` (first the public repo discipline above + the repo's own leak gate, full tests green); "
               "otherwise finish with a local commit (tests green), `backlog block --text 'waiting for Alex to review the diff before pushing: …'`, ⛔ no push, ⛔ no done.")

def push_rule(spec: ExtRepo) -> str:
    return PUSH_PUBLIC if spec.public else PUSH_PRIVATE


def _card_vars(spec: ExtRepo) -> dict:
    return dict(push_rule=push_rule(spec), repo=spec.id, expert=spec.expert, what=spec.what, remote=spec.remote, guide_note=spec.guide_note,
                push_note=("\n  " + spec.push_note) if spec.push_note else "", release_note=spec.release_note,
                report_note=spec.report_note, marker=marker(spec),
                pkgdir=(f"{spec.package_root}/{spec.package}/" if spec.package_root else f"{spec.package}/"),
                public_rules=_PUBLIC_RULES if spec.public else "")


def card_text(spec: ExtRepo) -> str:
    """System prompt body of the expert session (the `--agents` prompt; per-repo differences all come from the registry)."""
    return _CARD.format(**_card_vars(spec))


def agents_json(spec: ExtRepo, expert: C.Expert) -> str:
    """Value of `claude --agents <json>`: defines this expert (external repos have no Gideon `.claude/agents/`); `--agent <id>` then selects it."""
    import json
    return json.dumps({expert.id: {"description": f"{expert.title}. {expert.summary}".replace("\n", " "),
                                   "prompt": card_text(spec)}}, ensure_ascii=False)


def adapt_prompt(text: str, spec: ExtRepo, gideon_root: Path) -> str:
    """Gideon's existing continuation / repair prompts used on an external-repo session: `bin/gideon-dev` becomes absolute; public repos turn "commit and push" into no push and say so."""
    text = abs_gideon(text, gideon_root)
    if spec.public:
        text = text.replace("commit and push, then run", "commit locally (⛔ public repo: no push without Alex's consent), then run")
        text += "\n⛔ public repo: not pushed by default: unless the item's notes / acceptance say 「Alex 同意推」, no `git push`, no `backlog done`; `backlog block` instead and ask Alex to review the diff."
    return text


_GIDEON_BIN_RE = re.compile(r"(?<![\w/.\-])bin/gideon-dev\b")


def abs_gideon(text: str, gideon_root: Path) -> str:
    """Relative `bin/gideon-dev` in a prompt → absolute path in the Gideon repo (external worktrees don't have it). Absolute ones are left alone."""
    return _GIDEON_BIN_RE.sub(f"{gideon_root}/bin/gideon-dev", text)


PROMPT = """You are {expert}, sent by Gideon's `gideon-dev dispatch` to do one backlog item **unattended**. Alex is away; don't wait for a reply.

## Working directory: a separate git worktree of the {repo} repo
You are in `{worktree}` (branch `{branch}`, cut from origin/main of {repo}); this is the **{repo}** repo ({what}), not the Gideon repo. Edit and commit only here;
⛔ don't touch the main clone `{checkout}` ({main_note}), ⛔ no git stash, ⛔ don't cd into the Gideon repo to change things. Push: `git push origin HEAD:main`; if rejected (someone pushed first), `git pull --rebase origin main` and push again.
Whether it was pushed is decided only by `{gdev} landed HEAD` (run in this worktree; rc 0 = on origin/main; rc 2 = can't tell, ⛔ don't treat it as not pushed and re-push), ⛔ never by the push command's exit code;
if this repo's pre-push is red, fix the error itself, ⛔ --no-verify.

## Item {id} ({priority}, {kind}, domain expert {expert})
{title}

Acceptance:
{acceptance}

Notes: {notes}

Recent log:
{log}

## How
1. First `{gdev} backlog start {id}` (the item lives in Gideon's database, the command writes it directly, nothing to commit). Then read this repo's `AGENTS.md`, `REVIEW_GUIDE.md` ({guide_note}) and knowledge index (the read gate blocks writes until you have; ⛔ no bypassing),
   this repo's own discipline applies; your system prompt has its finishing steps and boundaries.
2. You write code, tests and docs. Sub-agents are started synchronously (Agent with explicit `"run_in_background": false`). **Don't use Gideon's flow gates / Gideon's rules** (those govern the Gideon repo only).
3. Finish per this repo's REVIEW_GUIDE definition of done: tests (full, green), docs, commit and push (pre-push green). {push_rule}
   **Size**: if you expect to change >40 files, split first: `{gdev} backlog add --expert {expert} --title … ` into follow-up items and do only the first piece here.
   {push_note}
4. Done (pushed): commit and push first (`{gdev} landed HEAD` rc 0), then `{gdev} backlog done {id} --evidence '<pushed commit id>;实测:<result of running it where it really runs>;知识:<doc or knowledge card newly written / updated in this repo>'`
   (without a 「实测」 (live test) section verification fails; if a live test is truly impossible write 「实测: n/a — <reason>」; **always capture knowledge**: write new pitfalls / facts into this repo's knowledge base and point 「知识:」 at that file, if there is truly none write 「知识: 无新知识 — <reason>」;
   done checks in this worktree that the commit id and HEAD are on origin/main and refuses otherwise; pure verification without code changes writes 「no code commit」). Put the delivery report into evidence too: {report_note}. Then run
   {done_cmd}
5. Needs Alex's decision or presence (public content / release permission / a production config change with irreversible risk / tapping something on a device), or cannot be fixed:
   `{gdev} backlog block {id} --text '<where it is stuck, what Alex needs to do>'`, {block_push}, then run
   {block_cmd}
   If the main session can do it → start the block text with 「主会话:<what to do>」; code is live and only a real event is needed for acceptance → start with 「等实测:<what Alex should look at next time>」.
6. ⛔ Do only this item; don't touch others, no further dispatch, no --no-verify, ⛔ don't touch the Gideon repo or other external repos. Dispatch reads back the item status, working tree and origin/main to verify.
"""


def prompt(spec: ExtRepo, *, worktree: Path, branch: str, gideon_root: Path, it, done_cmd: str, block_cmd: str) -> str:
    bullets = "\n".join(f"- {a}" for a in it.acceptance) or "- (none given; decide from title and notes, record it in evidence)"
    log = "\n".join(f"- {e['at']} {e['text']}" for e in prompt_log(it)) or "- (none)"
    return PROMPT.format(
        expert=spec.expert, repo=spec.id, what=spec.what, worktree=worktree, branch=branch, checkout=spec.checkout,
        main_note=spec.main_note, guide_note=spec.guide_note, gdev=f"{gideon_root}/bin/gideon-dev", id=it.id,
        priority=it.priority, kind=it.kind, title=it.title, acceptance=bullets, notes=it.notes or "(none)", log=log,
        push_note=spec.push_note, report_note=spec.report_note, done_cmd=done_cmd, block_cmd=block_cmd,
        push_rule=push_rule(spec), block_push=("a local commit is enough (⛔ public repo, no push)" if spec.public else "commit and push if there are changes"))


# ---------------------------------------------------------------- done / verification criteria

_KNOWLEDGE_RE = re.compile(r"知识\s*[:：]([^;；\n]*)")
_TOKEN_RE = re.compile(r"[\w.\-/]+")


def _committed(wt: Path, rel: Path) -> bool:
    """rel is in the worktree's HEAD (committed; gitignored / uncommitted files don't count, only pushed ones reach origin/main)."""
    try:
        p = subprocess.run(["git", "-C", str(wt), "cat-file", "-e", f"HEAD:{rel.as_posix()}"], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0


def receipt_problem(evidence: str, wt: Path) -> str:
    """Knowledge receipt (external-repo version, same shape as `knowledgereceipt`): `知识: 无新知识 — <reason ≥6 chars>`, or points at a **committed** file in this repo's worktree.
    External repos keep knowledge in their own repo, not under Gideon's knowledge/."""
    from . import knowledgereceipt as KR
    segs = [m.group(1).strip() for m in _KNOWLEDGE_RE.finditer(evidence or "")]
    if not segs:
        return "knowledge receipt missing: write 「知识:<path of the doc or knowledge card newly written / updated in this repo>」 or 「知识: 无新知识 — <reason, ≥6 chars>」"
    why = ""
    for seg in segs:
        if (none := KR.NONE_RE.match(seg)):
            if KR._chars(none.group(1)) >= KR.MIN_REASON:
                return ""
            why = f"「知识: 无新知识」 needs a reason (≥{KR.MIN_REASON} chars)"
            continue
        for tok in _TOKEN_RE.findall(seg):
            rel = Path(tok)
            if not rel.is_absolute() and ".." not in rel.parts and (Path(wt) / rel).is_file() and _committed(Path(wt), rel):
                return ""
        why = why or f"knowledge receipt {seg[:60]!r} does not point at a committed file in this repo's worktree"
    return why


def git_toplevel(cwd: Path) -> Path | None:
    try:
        p = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def remote_slug(root: Path) -> str:
    """Normalised remote `host/owner/repo` of root's origin; unreadable → empty string."""
    try:
        p = subprocess.run(["git", "-C", str(root), "config", "--get", "remote.origin.url"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    url = p.stdout.strip() if p.returncode == 0 else ""
    m = re.match(r"^https?://(?:[^@/]+@)?([\w.\-]+)/(.+?)(?:\.git)?/?$", url) or \
        re.match(r"^(?:ssh://)?(?:[\w.\-]+@)?([\w.\-]+)[:/](.+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def done_root(cur, cwd: Path, repos: tuple[ExtRepo, ...] | None = None, *, want: Path | None = None) -> tuple[ExtRepo, Path] | None:
    """(repo entry, worktree root) when `backlog done` runs in **this item's own worktree** of an external repo (`want` = the worktree dispatch created for it;
    not given = only the remote must match); cwd elsewhere (main session closing from the Gideon repo, that repo's main clone / another worktree) → None, checked the Gideon way
    (only 「no code commit」-type closes pass then, and commit ids must be written `<repo>@<sha>`)."""
    spec = for_item(cur, repos)
    if spec is None:
        return None
    top = git_toplevel(cwd)
    if top is None or remote_slug(top) != spec.remote:
        return None
    if want is not None and top.resolve() != Path(want).resolve():
        return None
    return spec, top


def done_gates(spec: ExtRepo, root: Path, evidence: str) -> tuple[str, str, dict]:
    """External-repo version of `unblock.done_gates`: commit ids checked against this repo's origin/main (`donelanded.check`, in the worktree it requires HEAD pushed and a clean tree),
    knowledge receipt against this repo's files. Gideon's findings receipt / diagram receipt / dev-review state apply to the Gideon repo only."""
    from . import donelanded as DL
    land = DL.check(root, evidence, ops=False)
    if land.problem:
        return land.problem, evidence, {}
    if bad := receipt_problem(land.evidence, root):
        return f"knowledge receipt missing: {bad}", land.evidence, {}
    return "", land.evidence, dict(land.remapped)
