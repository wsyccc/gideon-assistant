# -*- coding: utf-8 -*-
"""backlog done checks that the commits reached origin/main (rule: done only after it is really written and committed).

**Problem**: an item was marked done before its code was pushed (serial pre-push kept failing + rejected for being behind main); the commit id in evidence was
the pre-rebase one, absent from main; `dispatch.next_item` judges dependencies only by `status == done`, so dependents were dispatched before the code was in main.
landed was only checked at dispatch wrap-up, not by `backlog done` itself.

**Criteria** (`check`, called by `bin/gideon-dev backlog done` after done_gate / receipts; rejections are printed as done-rejected,
which selfheal classes under the done-gate flow and doesn't report to Alex):
1. `git fetch origin` once first; failure → can't tell → **reject** (⛔ can't tell counted as pass).
2. Commit ids in evidence (`candidates`: 7–40 hex chars, not preceded by `-` `@` `/` `.` etc., ⛔ backlog ids bl-… / uuid segments /
   strings in paths; all-letter English words like defaced don't count; all-digit only if it really is a local commit) are checked one by one:
   - a local commit → `pushgate.check_landed(fetch=False)` (same as `bin/gideon-dev landed` and dispatch verification).
   - known locally but not a commit (blob / tree) → not a commit id, skip.
   - unknown locally, contains letters, and its clause (split on ; ; newline) says "commit" (or the Chinese word) → can't tell → reject, offering two ways: fix a typo;
     write another repo's commit as `<repo>@<sha>`. Unknown strings outside such clauses (file hashes, dev-harness origin/main ids, dev-review run ids,
     mail ids — every false block in a replay of 99 real done evidences was one of these) aren't treated as commit ids.
3. A commit not on origin/main → first try matching by rebase (`rebased_match`): in `merge-base(commit, origin/main)..origin/main`
   (at most `MAX_SCAN`) find one with the same "subject + author time + author email" and the same set of changed files (rebase keeps author info; Alex's identity
   is shared by all sessions, hence the file comparison), else match by
   `git patch-id --stable`; a match counts as landed, **the id in evidence is replaced with the one on main** and a note added.
   No match → reject, saying which one isn't in main.
4. **In the item's own linked worktree (made by dispatch) and not ops** → the current HEAD must be on origin/main too (no done with unpushed commits),
   and tracked files must have no uncommitted changes (`status --porcelain --untracked-files=no`; on a new worktree with HEAD = origin/main,
   checking HEAD alone won't stop "edited, not committed, done"); not-landed / unknown / dirty all reject.
   **Main checkout / ops skip these two**: the main checkout is shared, others' unpushed commits / WIP shouldn't block the main session or Alex closing items; ops sessions run in it,
   and dispatch verification likewise skips the git tree for ops. In the main checkout the commit ids in evidence are what is checked.
   Linked worktree test: `--absolute-git-dir` ≠ `--git-common-dir`; can't tell → reject.
6. Nothing to check (no commit-like string in evidence and no tree check) → no fetch (so ops items can still be closed with network / credentials broken).
   fetch has a timeout and no interaction (`GIT_TERMINAL_PROMPT=0`); a hang / lost lock counts as can't tell.
5. No commit id at all in evidence → must explicitly say "no code commit" (ops / pure checking) to pass; item 4 still applies.
   Dispatch wrap-up verification (`Dispatcher.tree_problems`) still checks the worktree for unpushed commits on items saying "no code commit".

⛔ Not in `backlog.apply_op`: that is pure state flow, also called by outbox replay / offline merge; fetching again there would bounce already verified done items.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import os
import subprocess

from . import pushgate as P

NO_CODE = "no code commit"
FETCH_TIMEOUT_S = 90               # a hung fetch (network / credential prompt) must not hang backlog done
MAX_SCAN = 3000                   # max origin/main commits searched for a rebase match (from the fork point; covers more than a day of multi-session commits)
SHORT = 8                         # shortest length written when replacing an id
# not preceded by alnum / _ - @ / . : backlog ids bl-xxxxxxxx, uuid segments from the 2nd, `dev-harness@sha`, strings in paths / URLs / file names don't count;
# not followed by alnum / _ - : first uuid segment (followed by -), longer hashes; a period directly followed by a letter (abc1234.py) doesn't count either
REMAP_NOTE = "; remapped after rebase (old → on origin/main): "
SEG_RE = re.compile(r"[;；\n]")
COMMIT_CTX_RE = re.compile(r"提交|commit", re.I)
SHA_RE = re.compile(r"(?<![0-9A-Za-z_@/.\-])([0-9a-f]{7,40})(?![0-9A-Za-z_\-])(?!\.[0-9A-Za-z_])")   # ASCII: `abc1234.` followed by CJK still matches


@dataclass
class Result:
    problem: str = ""                                      # empty = pass
    evidence: str = ""                                     # evidence to write into the item on pass (ids may be replaced)
    remapped: dict[str, str] = field(default_factory=dict)  # old id in evidence → id on main
    checked: list[str] = field(default_factory=list)       # commits checked (full sha)


def candidates(evidence: str) -> list[tuple[str, bool]]:
    """Commit-id-like strings in evidence → [(string, must be a commit)]; deduped in order (must if anywhere). All letters doesn't count;
    must be a commit = contains letters and its clause says "commit"; the rest are checked only if a local commit."""
    out: dict[str, bool] = {}
    for seg in SEG_RE.split(evidence or ""):
        ctx = bool(COMMIT_CTX_RE.search(seg.replace(NO_CODE, "")))   # the "no code commit" marker itself isn't commit context
        for m in SHA_RE.finditer(seg):
            tok = m.group(1)
            if not re.search(r"[0-9]", tok):
                continue
            out[tok] = out.get(tok, False) or (ctx and bool(re.search(r"[a-f]", tok)))
    return list(out.items())


def _kind(root: Path, tok: str, git: P.GitFn) -> tuple[str, str]:
    """→ ("commit", full sha) / ("other", "") / ("missing", reason)."""
    rc, out = git(root, "cat-file", "-t", tok)
    if rc != 0:
        return ("ambiguous" if "ambiguous" in (out or "").lower() else "missing"), (out or "").strip()[:160]
    if out.strip() != "commit":
        return "other", ""
    return "commit", P.resolve(root, tok, git)


def _numstat(root: Path, sha: str, git: P.GitFn) -> str | None:
    """Added / removed line counts per file (with names); an amend with changes / conflict edits changes them."""
    rc, out = git(root, "diff-tree", "--no-commit-id", "--numstat", "-r", "--root", sha)
    return "\n".join(sorted(out.splitlines())) if rc == 0 else None


def rebased_match(root: Path, sha: str, *, want: str = "origin/main", git: P.GitFn = P.default_git) -> str:
    """Commit not on want → the same change on want after rebase (full sha); no match / can't compute → "".
    First compare "subject + author time + author email + per-file line counts" (rebase keeps author info; context conflicts change patch-id but not counts),
    then patch-id (matches even if the subject was edited)."""
    rc, base = git(root, "merge-base", sha, want)
    if rc != 0 or not base.strip():
        return ""
    rc, out = git(root, "rev-list", f"--max-count={MAX_SCAN}", f"{base.strip()}..{want}")
    if rc != 0:
        return ""
    commits = out.split()
    if not commits:
        return ""
    fmt = "--format=%H%x1f%s%x1f%at%x1f%ae"
    rc, me = git(root, "log", "-1", fmt, sha)
    if rc == 0 and me.count("\x1f") == 3:
        _, *key = me.strip().split("\x1f")
        rc, lines = git(root, "log", "--no-walk=unsorted", fmt, *commits)
        if rc == 0:
            hits = [ln.split("\x1f")[0] for ln in lines.splitlines()
                    if ln.count("\x1f") == 3 and ln.split("\x1f")[1:] == key]
            # same person, second and subject can still be two changes (Alex's identity is shared by all sessions; amend keeps author time): also require equal
            # per-file line counts
            if len(hits) == 1 and (mine := _numstat(root, sha, git)) is not None and _numstat(root, hits[0], git) == mine:
                return hits[0]
    pid = P.patch_id(root, sha, git)
    if not pid:
        return ""
    pids = P._range_patch_ids(root, commits, git) or {}
    return pids.get(pid, "")


def _rewrite(evidence: str, remap: dict[str, str]) -> str:
    def sub(m: re.Match) -> str:
        tok = m.group(1)
        new = remap.get(tok)
        return new[:max(len(tok), SHORT)] if new else tok
    out = SHA_RE.sub(sub, evidence)
    note = ", ".join(f"{old}→{new[:max(len(old), SHORT)]}" for old, new in remap.items())
    # ⛔ don't write "commit" in this note: on reopen + resubmit the old ids must not be treated as must-know commits (other machines / after gc would wrongly reject)
    return f"{out}{REMAP_NOTE}{note}"


def default_fetch(root: Path, remote: str) -> tuple[int, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        p = subprocess.run(["git", "-C", str(root), "fetch", "-q", remote], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=env, timeout=FETCH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return 124, f"git fetch did not return within {FETCH_TIMEOUT_S}s"
    except OSError as e:
        return 127, str(e)
    return p.returncode, (p.stdout + p.stderr).strip()


def own_worktree(root: Path, git: P.GitFn = P.default_git) -> bool | None:
    """Is root a linked worktree (the kind dispatch makes per item)? Main checkout → False; can't tell → None."""
    rc1, gd = git(root, "rev-parse", "--absolute-git-dir")
    rc2, cd = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc1 != 0 or rc2 != 0 or not gd.strip() or not cd.strip():
        return None
    return Path(gd.strip()).resolve() != Path(cd.strip()).resolve()


def check(root: Path, evidence: str, *, ops: bool = False, remote: str = "origin", branch: str = "main",
          git: P.GitFn = P.default_git, fetch=None) -> Result:
    """For `backlog done`: every commit id in evidence is on origin/<branch>; in the item's own linked worktree (not ops)
    HEAD must be too and tracked files unchanged. Criteria in the module docstring. fetch = (root, remote) → (rc, output), default a real fetch with timeout."""
    want = f"{remote}/{branch}"
    res = Result(evidence=evidence)
    cands = candidates(evidence)
    if not cands and NO_CODE not in (evidence or ""):
        res.problem = (f"no commit id in evidence: give the commit pushed to {want} (see `git log --oneline {want} -5`); "
                       f"items without code changes (ops / pure checking) state \"{NO_CODE}\"")
        return res
    tree = False
    if not ops:
        own = own_worktree(root, git)
        if own is None:
            res.problem = f"can't tell whether {root} is the item's own worktree (not a git repo?) -- ⛔ can't tell is not a pass"
            return res
        tree = own
    if not cands and not tree:
        return res                        # says "no code commit" and no tree check: nothing depends on origin, ⛔ block over a failed fetch
    rc, out = (fetch or (default_fetch if git is P.default_git else (lambda r, rem: git(r, "fetch", "-q", rem))))(root, remote)
    if rc != 0:
        res.problem = (f"can't fetch the latest {remote}, so can't tell whether commits are on {want} (⛔ can't tell is not a pass): "
                       f"{(out or f'rc={rc}')[:200]}; network / credentials / another fetch holding the lock -- retry done later")
        return res
    bad: list[str] = []
    commits: list[tuple[str, str]] = []
    for tok, must in cands:
        kind, info = _kind(root, tok, git)
        if kind == "commit" and info:
            commits.append((tok, info))
        elif kind == "ambiguous" and must:
            bad.append(f"{tok} is too short, several local objects match -- write more (at least 10 chars)")
        elif kind == "missing" and must:
            bad.append(f"{tok} is unknown locally (fix a typo; write another repo's commit as `<repo>@{tok}`)")
    if not commits and not bad and NO_CODE not in (evidence or ""):
        res.problem = (f"no commit id in evidence: give the commit pushed to {want} (see `git log --oneline {want} -5`); "
                       f"items without code changes (ops / pure checking) state \"{NO_CODE}\"")
        return res
    revs = [sha for _, sha in commits] + (["HEAD"] if tree else [])
    landings = P.check_landed(root, revs, remote=remote, branch=branch, fetch=False, git=git) if revs else []
    per, head = landings[:len(commits)], (landings[-1] if tree else None)
    for (tok, sha), land in zip(commits, per):
        if land.state == P.LANDED:
            res.checked.append(sha)
            continue
        if land.state == P.NOT_LANDED and (new := rebased_match(root, sha, want=want, git=git)):
            res.remapped[tok] = new
            res.checked.append(new)
            continue
        bad.append(f"{tok} is not on {want} (no subject / patch-id match after rebase either) -- push first, then `bin/gideon-dev landed {tok}`"
                   if land.state == P.NOT_LANDED else f"{tok} can't be judged: {land.why}")
    if head is not None and head.state == P.NOT_LANDED:
        rc, n = git(root, "rev-list", "--count", f"{want}..HEAD")
        bad.append(f"the current worktree HEAD has {n.strip() if rc == 0 else '?'} commits not pushed to {want} "
                   f"(see `git log --oneline {want}..HEAD`) -- push first")
    elif head is not None and head.state == P.UNKNOWN:
        bad.append(f"can't judge the current worktree HEAD: {head.why}")
    if tree:
        rc, st = git(root, "status", "--porcelain", "--untracked-files=no")
        if rc != 0:
            bad.append(f"can't judge the worktree state (git status failed): {(st or '')[:160]}")
        elif st.strip():
            files = ", ".join(ln.strip().split(maxsplit=1)[-1] for ln in st.splitlines()[:5])   # output was stripped as a whole, so the first line lost its status column space
            bad.append(f"the worktree has uncommitted changes ({files}) -- commit and push what's needed, revert the rest")
    if bad:
        res.problem = f"commits not in {want} (done only after really committed): " + "; ".join(bad)
        return res
    if res.remapped:
        res.evidence = _rewrite(evidence, res.remapped)
    return res
