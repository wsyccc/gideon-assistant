# -*- coding: utf-8 -*-
"""dev-review: code changes get an adversarial review by a second agent (tier chosen via `gideon.agents.runner`), with the
verdict saved; at commit time code files not covered by any saved record get a "review debt" backlog item (not
blocking), and dispatch verification lists it in its report.

Aligned with a sibling harness's require-dev-review (only records review debt, never blocks commits, to avoid hurting
unattended dispatch sessions).

## Two entry points
- `bin/gideon-dev review [--base REF]`: run one adversarial review of a diff. By default the index is reviewed if it has
  changes; otherwise "merge-base with origin/main .. HEAD" (all changes of the dispatch branch). The default start is
  `default_base` (the earliest of branch point / merge-base / each blocker's base). `--base` names another start (one no
  later than the base of a blocker's review clears that blocker). Calls `gideon.agents.runner.run_agent` (strong-model
  review chain `[dev_review]`, see the dev-review card; the record stores model / fallbacks).
  The verdict (`verdict` + `findings`) is saved to `.rules-gate/review/<digest>.json` (gitignored with `.rules-gate/`);
  the file name is a digest of `{path: mode:blob sha}` covered by this diff — same coverage and content (incl. file
  mode) means the same record, not recomputed; deleted files are keyed by the `mode:sha` of their content before
  deletion (there's no "content after", but deleted content deserves review too).
- `commitgate.check` (githooks/commit-msg) computes this extra check only when the commit itself is about to pass (not
  for attempts rejected by other gates): do the current `mode:sha`s of staged code files (`commitgate.CODE_RE`, tests
  excluded) appear in any saved record — if not, they're unreviewed. NOT blocking (review needs the network and a
  model; commits don't wait): instead `record_debt` creates / extends a `kind=chore` backlog item titled
  `Review debt: <current branch>`; an open item with the same title gets a note appended, else a new one is created; if
  the backlog DB is unreachable it's swallowed (only a warning printed; the commit doesn't fail).

`dispatch.Dispatcher.verify` additionally checks open "review debt" items on this branch and writes them into `Verdict.detail` (reads the local backlog only; never starts a real review).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import commitgate as CG

REVIEW_DIR = Path(".rules-gate") / "review"
DEBT_TITLE_PREFIX = "Review debt: "
SEVERITIES = ("high", "medium", "low")
BLOCKING = ("high", "medium")     # these two must be fixed (confirmed by re-review) before done; only low becomes review debt
STATE_PREFIX = "state-"           # .rules-gate/review/state-<branch>.json: unfixed high/medium on this branch
_READ_ERRS = (ValueError, RuntimeError, OSError, LookupError, TypeError)   # DB / config / file unreadable (BacklogError, ConfigError are ValueErrors; DbError is a RuntimeError)
DEFER_MIN_ROUNDS = 3              # after this many re-review rounds a blocker may be handed to a registered follow-up item and released
ANCESTOR_PROBE = 30               # `_unreviewable` probes this many ancestors before the tightest covering start
MAX_DIFF_CHARS = 60_000          # max diff size fed to the model per review; beyond it, review fully in batches by file / hunk
MAX_BATCHES = 6                  # default max number of batches (cost control); more / can't be split = truncated review (no coverage, no round); `--all-batches` reviews all
OVERSIZE_BYTES = 100_000         # `--all-batches`: cap for an unsplittable single hunk sent as its own batch; with the prompt it must fit a single agy / claude command-line argument
MANIFEST_MAX = 6_000             # cap (bytes) on the "files of all batches" list in each batch prompt: however many files, it must not blow up the prompt
#: Kept about as short as the original wording: batch sizing (`split_batches`) reserves room for these markers.
_EXTRA_HEAD = ("# Lines removed after the old blocker review (unseen in base..HEAD): "
               "is removing them safe")
_CONT = "# (cont: same file / hunk)"
PROMPT = """You are doing an adversarial review of a code change (a second pair of eyes, not the author). Goal: find real
correctness problems (logic errors, edge cases, resource leaks, concurrency / idempotency issues, security holes), not
style nits. Scope: {scope}.

diff (may be truncated):
```diff
{diff}
```

You have read-only access to other files in the repo for context, but **the diff above is authoritative** — files in the
worktree may be newer than the diff (e.g. unstaged changes to the same file); those are not under review.

One more thing: if this change adds code calling an LLM / agent (a new `run_agent(...)` call or a new
`AgentTask(...)`), consider whether the step the agent is asked to do **could be deterministic code instead** — if so,
report it as a finding (severity low or medium) and explain why and roughly how it could be decided.

Output a single JSON object containing:
- "verdict": "pass" if no problems found, "concerns" otherwise
- "findings": an array, each {{"file": "path", "summary": "one sentence describing the problem", "severity": "high|medium|low"}};
  an empty array [] if nothing. severity is required: high = will break / lose data / security hole, must fix; medium =
  a real logic / edge-case / idempotency problem, must fix; low = minor or an improvement, recorded as debt for later
Output nothing but the JSON."""


@dataclass
class Verdict:
    ok: bool                       # whether it ran (NOT the same as verdict == "pass"; no code changes also counts as ok)
    backend: str = ""
    findings: list[dict] = field(default_factory=list)
    detail: str = ""
    model: str = ""                # model that actually reviewed (per the tier table codex.review / agy.review / claude.review)
    fallbacks: list[str] = field(default_factory=list)   # earlier tiers that failed and why ("codex:unavailable(…)"), written to the output and record, ⛔ no silent fallback


def fallback_notes(res) -> list[str]:
    """Earlier tiers of this call that failed and why (`backend:status(detail)`); the successful and skipped ones are not listed."""
    from ..agents.creds import scrub        # backend error bodies may carry keys / tokens: scrub before they reach records and notices
    return [f"{a.backend}:{a.status}" + (f"({scrub(a.detail)[:160]})" if a.detail else "")
            for a in (getattr(res, "attempts", None) or []) if a.status not in ("ok", "skipped")]


def reviewer_model(backend: str) -> str:
    from ..agents.modeltiers import resolve
    return resolve(backend, "review").model if backend in ("codex", "agy", "claude") else ""


# ---------------------------------------------------------------- git reads (real subprocess; commitgate / the CLI use
# the real working dir, unlike dispatch.py, which needs an injectable git callable for FakeGit tests)

def _run_git(root: Path, *args: str) -> str:
    # core.quotepath=off: non-ASCII paths come out raw; quoted / escaped by git, `_is_code_path` wouldn't recognize them and
    # whole files would skip review (affects every `--raw` / `--name-only` call without -z)
    return subprocess.run(["git", "-C", str(root), "-c", "core.quotepath=off", *args],
                          capture_output=True, text=True, check=True).stdout


def current_branch(root: Path) -> str:
    """Current branch name. Not `rev-parse --abbrev-ref HEAD` — before the first commit (unborn HEAD) it fails with rc 128
    (commitgate reaches here before the first commit); `symbolic-ref` reads the name even on an unborn branch. A detached
    HEAD (no symbolic ref) fails too and falls back to the literal "HEAD" — the title still works, just imprecise; recording debt must not blow up."""
    try:
        return _run_git(root, "symbolic-ref", "--short", "HEAD").strip() or "HEAD"
    except subprocess.CalledProcessError:
        return "HEAD"


def merge_base_with_main(root: Path, remote_branch: str = "origin/main") -> str:
    return _run_git(root, "merge-base", remote_branch, "HEAD").strip()


def _is_ancestor(root: Path, a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", a, b],
                          capture_output=True, text=True).returncode == 0


def _rev(root: Path, ref: str) -> str:
    try:
        return _run_git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
    except subprocess.CalledProcessError:
        return ""


def branch_start(root: Path) -> str:
    """Which commit this branch was created from: the sha of the **latest** "branch: Created from …" or
    "branch: Reset to …" entry in the branch reflog — dispatch reopening a same-named branch with `worktree add -B`
    records Reset to, and the most recent one wins. After the branch is pushed to main, merge-base(origin/main, HEAD)
    == HEAD and can't recover the start; the reflog is still there (dispatch branches are deleted only after merging).
    The start must still be an ancestor of HEAD (not accepted if the branch was reset onto another history). Unreadable / not an ancestor -> empty string."""
    branch = current_branch(root)
    if branch == "HEAD":
        return ""
    try:
        out = _run_git(root, "reflog", "show", "--format=%H%x09%gs", f"refs/heads/{branch}")
    except subprocess.CalledProcessError:
        return ""
    start = ""
    for line in out.splitlines():                  # newest -> oldest; the first hit is the latest (re)creation
        sha, _, subj = line.partition("\t")
        if subj.startswith(("branch: Created from", "branch: Reset to")):
            start = sha.strip()
            break
    head = _rev(root, "HEAD")
    if not start or not head or start == head or not _is_ancestor(root, start, head):
        return ""
    return start


def _blocker_base(blk: dict, legacy: str) -> str:
    """Base of the review that produced the blocker (staged review = HEAD at the time); old blockers recorded without a base use the branch point."""
    return str(blk.get("base") or "") or legacy


_META = ("old mode", "new mode", "new file mode", "deleted file mode", "Binary files", "rename from", "rename to")
_FILE_HDR = re.compile(r"^diff --git a/(\S+) b/(\S+)$")    # paths with spaces / quotes aren't recognized -> fail closed
_HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")


def _hunk_spans(root: Path, a: str, path: str, *, keep_pure_deletions: bool = True) -> list[tuple[int, int]]:
    """Spans of each hunk of `git diff -U0 a HEAD -- path` on the HEAD side (line n -> 2n, the gap after it -> 2n+1; changed
    lines include gaps on both sides, a pure deletion = that gap), merged into non-overlapping intervals. Used to decide
    "did this re-review's diff show every line added / changed after the blocker that is still in HEAD"."""
    spans = []
    for line in _run_git(root, "diff", "-U0", "--no-color", a, "HEAD", "--", path).splitlines():
        m = _HUNK.match(line)
        if m:
            c, d = int(m[1]), (int(m[2]) if m[2] is not None else 1)
            if d > 0:
                spans.append((2 * c - 1, 2 * (c + d - 1) + 1))
            elif keep_pure_deletions:
                spans.append((2 * c + 1, 2 * c + 1))
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _mode_at(root: Path, rev: str, path: str) -> str:
    out = _run_git(root, "ls-tree", rev, "--", path).strip()
    return out.split(" ", 1)[0] if out else ""


def _dirty_code(root: Path) -> bool:
    """Uncommitted code file changes in the worktree / index."""
    for line in _run_git(root, "status", "--porcelain", "--no-renames", "--untracked-files=all").splitlines():
        if _is_code_path(line[3:].strip().strip('"')):
            return True
    return False


def _cached(cache: dict, key, fn, *args):
    if key not in cache:
        cache[key] = fn(*args)
    return cache[key]


def covered(root: Path, base: str, reviewed: set[str] | None, blk: dict, legacy: str = "",
            cache: dict | None = None, attached: bool = False) -> bool:
    """Does this `base..HEAD` re-review cover this blocker (rules in docs/design/dev-review-coverage.md)."""
    cache = {} if cache is None else cache
    xb = _blocker_base(blk, legacy)
    if not xb or not base:
        return False
    if blk.get("staged") and _rev(root, "HEAD") == _rev(root, xb):
        return False                    # no commit since the staged review reported it: it may still be in the worktree / index; not seen
    if _cached(cache, "dirty", _dirty_code, root):
        return False                    # code worktree not clean: the re-review sees commits, not the worktree copy (the trigger file may be elsewhere)
    # `also`: deletions with later bases attached to the prompt of the review that reported it (unseen_deletions) — all must hold, or they'll be attached again next time
    return all(_covered_from(root, base, reviewed, x, cache, attached) for x in [xb, *blk.get("also", [])])


def _covered_from(root: Path, base: str, reviewed: set[str] | None, xb: str, cache: dict,
                  attached: bool = False) -> bool:
    """attached: this review's prompt included `unseen_deletions(base)` (true only if run read them successfully) — hunks
    in xb..HEAD invisible in base..HEAD (deletions / replacements, reverts to base, whole files reverted to base) and file
    metadata were shown to the model, so file sets / line positions / modes no longer have to fall inside base..HEAD; binary code files can't be shown and still don't count."""
    if not _is_ancestor(root, base, xb):
        return False
    if reviewed is None:
        # base..HEAD has no code diff anymore: all hunks after xb (additions and deletions) were attached by run for the model to review;
        # the model is skipped only when nothing changed in code after xb
        return True
    try:
        since = code_blobs(_blob_map(_run_git(root, "diff", xb, "HEAD", "--raw", "-M", "--no-abbrev")))
        # Without the attachment, don't relax to "files identical in HEAD and base needn't be covered": that is exactly the
        # "reverted to an earlier base version, invisible in base..HEAD" case re-reviews must block; only shown-in-attachment counts as seen (attached)
        if not attached and not set(since) <= reviewed:
            return False
        if any(_cached(cache, (xb, path, "bin"), _is_binary_change, root, xb, path) for path in since):
            return False                # binary code file: content changes can't be shown to the model (base..HEAD only says differ) -> fail closed
        if attached or _rev(root, base) == _rev(root, xb):
            return True
        for path in since:
            # deletions aren't judged here: every hunk that deleted lines after the blocker is attached to this review's prompt by
            # `unseen_deletions` (in run), so the model really saw it; blocking here would make "fix = delete lines the branch added in earlier rounds" never clear
            mine = _cached(cache, (xb, path, "add"), lambda: _hunk_spans(root, xb, path, keep_pure_deletions=False))
            seen = _cached(cache, (base, path), _hunk_spans, root, base, path)
            m_xb, m_head, m_base = (_mode_at(root, r, path) for r in (xb, "HEAD", base))
            if m_xb != m_head and m_base == m_head:
                return False            # mode changed since xb and equals base again: invisible in base..HEAD
            if not all(any(lo <= x0 and x1 <= hi for lo, hi in seen) for x0, x1 in mine):
                return False
    except subprocess.CalledProcessError:
        return False
    return True


def _head_span(hdr: str) -> tuple[int, int] | None:
    """Position of a hunk header on the HEAD side (same notation as `_hunk_spans`); a pure deletion = None."""
    m = _HUNK.match(hdr)
    c, d = int(m[1]), (int(m[2]) if m[2] is not None else 1)
    return (2 * c - 1, 2 * (c + d - 1) + 1) if d > 0 else None


def unseen_deletions(root: Path, base: str, with_bases: bool = False, all_hunks: bool = False, parts: bool = False):
    """Hunks + file metadata after each blocker's base that are invisible in base..HEAD, attached to the re-review prompt so
    the model really sees them (dev-review-coverage.md): hunks deleting lines (incl. replacements reverting to base) are
    always attached, never filtered by position / text; pure additions whose HEAD position falls outside base..HEAD hunks
    (re-adding lines base had) are attached too. Code paths only.
    parts=True: return a list of pieces (`run` splits by piece when batching over the cap), not one joined string."""
    legacy = branch_start(root)
    base_rev = _rev(root, base)
    out, done, shown = [], set(), set()
    seen_at: dict = {}                                  # path -> hunk positions in base..HEAD
    xbs = [x for blk in _read_state(root).get("blockers", []) if isinstance(blk, dict)
           for x in [_blocker_base(blk, legacy), *blk.get("also", [])]]
    included: list[str] = []
    for xb in (_rev(root, x) for x in xbs):
        if not xb or xb in done or xb == base_rev or not _is_ancestor(root, base_rev, xb):
            continue
        done.add(xb)
        before = len(out)
        try:
            # split the whole -M diff by file section (never by new-path pathspec: lines deleted under the old path would be lost on rename).
            # Only collected when **both** old and new paths are code paths (never send non-code content to an external model); one
            # code and one not (non-code renamed to code) or an unparsable header = can't show it fully -> raise; run won't clear blockers this time (fail closed; never reuse the previous file's state)
            path, keep_file, hunks, meta = "", False, [], []
            sections: list[tuple[str, list[list[str]], list[str]]] = []
            touched = _code_touched(root, xb)            # only files with a code path among old / new paths (unrelated non-code files stay out)
            if not touched:
                continue
            for line in _run_git(root, "-c", "core.quotePath=false", "diff", "-U0", "-M", "--no-color",
                                 xb, "HEAD", "--", *touched).splitlines():
                if line.startswith("diff --git "):
                    m = _FILE_HDR.match(line)
                    if not m:
                        raise subprocess.CalledProcessError(1, "diff", output=f"unparsable file header: {line[:120]}")
                    old_code, new_code = _is_code_path(m[1]), _is_code_path(m[2])
                    if old_code != new_code:
                        raise subprocess.CalledProcessError(1, "diff", output=f"rename between code and non-code: {line[:120]}")
                    path, keep_file, hunks, meta = m[2], old_code, [], []
                    if keep_file:
                        sections.append((path, hunks, meta))
                elif not keep_file:
                    continue
                elif not hunks and line.startswith(_META):   # mode / binary / create / delete: the model must see them even without text hunks
                    if all_hunks and line.startswith("Binary files"):
                        # the no-code-diff path relies on this attachment as "reviewed" — binary code content can't be shown -> fail closed, don't clear this time
                        raise subprocess.CalledProcessError(1, "diff", output=f"binary code file: {path}")
                    meta.append(line)
                elif _HUNK.match(line):
                    hunks.append([line])
                elif hunks and line[:1] in ("-", "+"):          # the file header's ---/+++ come before the first @@ and never get here
                    hunks[-1].append(line)
            for path, hs, mt in sections:
                if mt and (path, tuple(mt)) not in shown:      # rename / delete / mode: regular re-reviews must see them too (callers depending on the old path)
                    shown.add((path, tuple(mt)))
                    out.append(f"--- {path} (relative to {xb[:9]}, file metadata)\n" + "\n".join(mt))
                for h in hs:
                    body = "\n".join(h)
                    span = _head_span(h[0])
                    want = (all_hunks or span is None or any(x.startswith("-") for x in h[1:])
                            or not any(lo <= span[0] and span[1] <= hi
                                       for lo, hi in _cached(seen_at, path, _hunk_spans, root, base, path)))
                    if want and (path, body) not in shown:
                        shown.add((path, body))
                        out.append(f"--- {path} (relative to {xb[:9]})\n{body}")
        except subprocess.CalledProcessError:
            raise       # never skip silently: covered relies on these attachments to not check deletions; unreadable means run won't clear blockers this time
        if len(out) > before:
            included.append(xb)
    text = out if parts else "\n".join(out)
    return (text, included) if with_bases else text


def _code_touched(root: Path, a: str) -> list[str]:
    """Old and new paths of files in a..HEAD (-M) whose new or old path is a code path (`--raw -z`, so paths with spaces / non-ASCII split correctly)."""
    parts = _run_git(root, "diff", "--raw", "-M", "-z", "--no-abbrev", a, "HEAD").split("\0")
    out: list[str] = []
    i = 0
    while i < len(parts) and parts[i].startswith(":"):
        status = parts[i].split()[-1]
        n = 2 if status[:1] in ("R", "C") else 1
        paths = parts[i + 1:i + 1 + n]
        if any(_is_code_path(x) for x in paths):
            out.extend(paths)
        i += 1 + n
    return sorted(set(out))


def _is_binary_change(root: Path, a: str, path: str) -> bool:
    return _run_git(root, "diff", "--numstat", a, "HEAD", "--", path).startswith("-\t-\t")


def _changed_since_blockers(root: Path, base: str) -> bool:
    """Any code file change (by raw: content, mode, binary all count) from each blocker's base (and also, with base as its ancestor) in state to HEAD."""
    legacy = branch_start(root)
    base_rev = _rev(root, base)
    for blk in _read_state(root).get("blockers", []):
        if not isinstance(blk, dict):
            continue
        for x in [_blocker_base(blk, legacy), *blk.get("also", [])]:
            xb = _rev(root, x)
            if xb and xb != base_rev and _is_ancestor(root, base_rev, xb) and \
                    code_blobs(_blob_map(_run_git(root, "diff", xb, "HEAD", "--raw", "-M", "--no-abbrev"))):
                return True
    return False


def default_base(root: Path) -> str:
    """Default review start: common ancestor of branch point / unmerged merge-base / each blocker's base (dev-review-coverage.md)."""
    head = _rev(root, "HEAD")
    try:
        mb = merge_base_with_main(root)
    except subprocess.CalledProcessError:
        mb = ""
    legacy = branch_start(root)
    cands = [legacy] if legacy else []
    if mb and mb != head:
        cands.append(mb)
    for blk in _read_state(root).get("blockers", []):
        xb = _blocker_base(blk, legacy) if isinstance(blk, dict) else ""
        if not xb or not _rev(root, xb):
            continue
        if not _is_ancestor(root, xb, head):        # not on HEAD's history after rebase / amend: take its common ancestor with HEAD
            try:
                xb = _run_git(root, "merge-base", xb, "HEAD").strip()
            except subprocess.CalledProcessError:
                continue
        xb = _rev(root, xb) or xb
        if xb != head:
            cands.append(xb)
    cands = list(dict.fromkeys(cands))
    if not cands:
        # no branch point and no blocker: before merging use merge-base; merged (== HEAD) / no origin/main = range undecidable
        # (run errors out asking for --base; never treated as "no changes")
        return mb if mb != head else ""
    if len(cands) == 1:
        return cands[0]
    try:                                            # common ancestor of all candidates even when not on one line (merge history)
        return _run_git(root, "merge-base", "--octopus", *cands).strip() or mb or head
    except subprocess.CalledProcessError:
        return mb or head


def _is_code_path(p: str) -> bool:
    """Same rule as the commit gate: `commitgate.CODE_RE`, tests excluded (`commitgate.TEST_RE`)."""
    return bool(CG.CODE_RE.match(p)) and not CG.TEST_RE.match(p)


def _blob_map(raw_diff_output: str) -> dict[str, str]:
    """Parse `git diff --raw -M` output -> {path: key used to decide "reviewed or not"}. Additions / modifications use the
    `mode:blob sha` after the change; deletions use the `mode:blob sha` before — what's reviewed is "the deleted content";
    deleting a code file should be reviewed too (e.g. a removed check); the diff shows the deleted content, there's just no
    "content after", so the content before is the key. The key includes mode (not just sha): a pure chmod +x (content and
    blob sha unchanged) is a real change for extension-less scripts under `bin/`/`githooks/`; comparing sha only would call
    it "unchanged = reviewed". Renaming a code file to a non-code path (e.g. `src/x.py` -> `notes.txt`, content moved
    verbatim) amounts to deleting that code; looking only at new paths would make it vanish entirely — neither reviewed
    nor recorded as debt; so the old path's pre-change content is recorded too (two issues found by real adversarial
    review runs: mode-only changes, renames out of code dirs)."""
    out: dict[str, str] = {}
    for line in raw_diff_output.splitlines():
        if "\t" not in line:
            continue
        meta, *paths = line.split("\t")
        fields = meta.split(" ")
        if len(fields) < 5 or not paths:
            continue
        old_mode, new_mode, old_sha, new_sha, status = fields[0], fields[1], fields[2], fields[3], fields[4]
        new_path = paths[-1]
        old_path = paths[0] if len(paths) > 1 else new_path
        if status.startswith("D"):
            out[new_path] = f"{old_mode}:{old_sha}"
            continue
        out[new_path] = f"{new_mode}:{new_sha}"
        if old_path != new_path and _is_code_path(old_path) and not _is_code_path(new_path):
            out[old_path] = f"{old_mode}:{old_sha}"   # code moved out of code dirs: record the old path as well, as a deletion
    return out


def staged_blobs(root: Path) -> dict[str, str]:
    return _blob_map(_run_git(root, "diff", "--cached", "--raw", "-M", "--no-abbrev"))


def branch_blobs(root: Path, base: str) -> dict[str, str]:
    return _blob_map(_run_git(root, "diff", f"{base}..HEAD", "--raw", "-M", "--no-abbrev"))


def code_blobs(blobs: dict[str, str]) -> dict[str, str]:
    """Keep only "code files" (same rule as the commit gate)."""
    return {p: s for p, s in blobs.items() if _is_code_path(p)}


# ---------------------------------------------------------------- saved records

def _digest(files: dict[str, str]) -> str:
    raw = "\n".join(f"{p}@{s}" for p, s in sorted(files.items()))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def record_path(root: Path, files: dict[str, str]) -> Path:
    return root / REVIEW_DIR / f"{_digest(files)}.json"


def save_record(root: Path, files: dict[str, str], v: Verdict, *, truncated: bool = False) -> Path:
    """`truncated=True` (the diff exceeded `MAX_DIFF_CHARS` and was truncated) is still saved — findings remain valid for
    the part seen and are worth keeping — but `files` don't count as "covered" (`reviewed_shas` skips this record's files):
    the model didn't see everything, so these files' current content can't be called reviewed, otherwise changes past the
    cut would wrongly pass commitgate (found by the adversarial review itself in a real run)."""
    p = record_path(root, files)
    if truncated:                 # truncated reviews are stored separately: ⛔ never overwrite a full review of the same content (that would make the commit gate record debt again)
        p = p.with_name(f"{p.stem}-truncated.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {"ts": time.time(), "backend": v.backend, "model": v.model, "verdict": v.detail, "findings": v.findings,
           "fallbacks": v.fallbacks, "files": files, "truncated": truncated}
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return p


def reviewed_shas(root: Path) -> dict[str, set[str]]:
    """{path: {reviewed mode:sha, …}} seen in saved records (aggregated across records); no dir / unreadable files -> skipped.
    `truncated` records (diff cut, the model didn't see it all) do NOT count as coverage — those files still count as unreviewed."""
    d = root / REVIEW_DIR
    out: dict[str, set[str]] = {}
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json")):
        try:
            body = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):   # ValueError covers JSONDecodeError and UnicodeDecodeError from non-UTF-8 content
            continue
        if not isinstance(body, dict):
            # valid JSON but the top level isn't an object (e.g. hand-edited into a list / a string): `.get` would crash and
            # propagate through commit-msg, turning the non-blocking debt mechanism into a real commit block — treat malformed
            # records as "no record" and skip; never let them affect other files' coverage.
            continue
        if body.get("truncated"):
            continue
        files = body.get("files")
        if not isinstance(files, dict):
            continue
        for p, sha in files.items():
            if isinstance(p, str) and isinstance(sha, str):
                out.setdefault(p, set()).add(sha)
    return out


def unreviewed(root: Path, blobs: dict[str, str]) -> list[str]:
    reviewed = reviewed_shas(root)
    return sorted(p for p, sha in blobs.items() if sha not in reviewed.get(p, set()))


def staged_debt(root: Path) -> list[str]:
    """Staged code files not covered by any saved record (for commitgate)."""
    return unreviewed(root, code_blobs(staged_blobs(root)))


# ---------------------------------------------------------------- run one adversarial review

def run(root: Path, base: str = "", run_agent_fn=None, all_batches: bool = False) -> tuple[Verdict, Path | None]:
    """Run one adversarial review of a diff. Staged changes -> review the index; otherwise base (default = merge-base with origin/main)..HEAD.
    The verdict is saved (unless there are no code changes or all three tiers fail); truncated diffs / pure deletions don't count as covered (see `save_record`).
    all_batches=True (`review --all-batches`): review everything with no batch limit (the way for large moves over `MAX_BATCHES`); other criteria unchanged."""
    if run_agent_fn is None:
        from ..agents.runner import run_agent as run_agent_fn
    raw_staged = _run_git(root, "diff", "--cached", "--raw", "-M", "--no-abbrev")
    staged_mode = bool(raw_staged.strip())       # any staged change (code or not) means reviewing the index; never touch origin/main
    head0 = _rev(root, "HEAD")                  # HEAD at review start: that's what is reviewed; if HEAD moves during review, old blockers aren't cleared
    with state_lock(root):                      # read-modify-write under one lock
        st0 = _read_state(root)
        if st0 and "rounds" not in st0:         # legacy state: persist the back-computed round count before reviewing — this run's record may
            _write_state(root, {**st0, "rounds": legacy_rounds(root, st0)})   # share the old record's digest; once overwritten with a newer ts it can't be counted
    snapshot = [x for x in st0.get("blockers", []) if isinstance(x, dict)]   # only clear those present at review start
    deletions_ok = True
    if staged_mode:
        raw, scope = raw_staged, "the index (git diff --cached)"
    else:
        base = base or default_base(root)
        if not base:
            return Verdict(False, detail="review range undecidable (no origin/main and no branch reflog start): pass --base <start>"), None
        base = _rev(root, base) or base         # fix it as a hash before reviewing: if branch names / refs move during review, counting still follows the reviewed range
        raw, scope = _run_git(root, "diff", f"{base}..HEAD", "--raw", "-M", "--no-abbrev"), f"{base}..HEAD"
    blobs = code_blobs(_blob_map(raw))
    extra, extra_parts, extra_bases = "", [], []
    if not staged_mode and snapshot:
        try:                                     # lines deleted / replaced after old blockers, invisible in base..HEAD, must be shown to the model too
            # with no code diff in base..HEAD, **every** hunk after xb (re-added lines too) is invisible -> attach all
            extra_parts, extra_bases = unseen_deletions(root, base, with_bases=True, all_hunks=not blobs, parts=True)
            extra = "\n".join(extra_parts)
        except subprocess.CalledProcessError:
            deletions_ok = False
    no_code = not blobs
    if no_code:                                  # this diff doesn't touch code
        if staged_mode or not snapshot:
            return Verdict(True, detail="no code changes to review"), None
        if not deletions_ok:
            return Verdict(True, detail="no code changes to review (deletions after old blockers unreadable; blockers not cleared this time)"), None
        if not extra:
            if _changed_since_blockers(root, base):
                # code changes after old blockers (mode / binary…) that can't be shown at all: never treat as "nothing changed"
                return Verdict(True, detail="no code changes to review (changes after old blockers can't be shown; blockers not cleared this time)"), None
            # all code changes reverted and none since the old blockers: clear per `covered`, without a pointless model call
            update_state(root, {}, [], full=_rev(root, "HEAD") == head0, base=base, no_code=True,
                         head=head0, only=snapshot)
            return Verdict(True, detail="no code changes to review"), None
    # The diff body is limited to the code paths in blobs (pathspec `--`), not the whole unfiltered diff: when the same index /
    # branch mixes in non-code files (credentials, .env, sample keys…), their content must not go to external Codex / Claude
    # (`safety.secrets-stay-on-host`; found by a real adversarial review run — the model being able to read cwd doesn't mean
    # the raw diff should be stuffed into the prompt indiscriminately).
    path_args = sorted(blobs)
    if staged_mode:
        code_diff = _run_git(root, "diff", "--cached", "--", *path_args)
    else:
        code_diff = _run_git(root, "diff", f"{base}..HEAD", "--", *path_args) if path_args else "(no code changes in base..HEAD)"
    diff_out = code_diff + (f"\n\n{_EXTRA_HEAD}\n" + extra if extra else "")
    # over the cap: review fully in batches by file / hunk; only unsplittable (a single line over the cap / more than MAX_BATCHES batches) is truncated
    batches = [diff_out] if len(diff_out) <= MAX_DIFF_CHARS else (
        _split_all(code_diff, extra_parts) if all_batches else split_batches(code_diff, extra_parts))
    truncated = batches is None
    over = ""                                    # what to do when truncated (goes into detail and run_note, visible in done / defer refusals too)
    if batches is None:
        over = _over_hint(None if all_batches else _split_all(code_diff, extra_parts))
        batches = [diff_out[:MAX_DIFF_CHARS] + "\n...(truncated)"]
    from ..agents.enginepref import review_chain
    from ..agents.modelprefs import Chain, override
    from ..agents.runner import AgentTask
    # code review order is fixed at codex → claude → agy (engine_prefs.toml [dev_review]); if the owner changed "code review" online, use that
    chain = override("code_review") or Chain(review_chain(), fixed=True)
    raw_findings: list[dict] = []
    verdicts, backends, fallbacks = [], [], []
    manifest = batch_manifest(batches) if len(batches) > 1 else ""
    for i, diff_text in enumerate(batches, 1):
        sc = scope if len(batches) == 1 else (
            f"{scope} (diff over the cap, fully reviewed in {len(batches)} batches by file; this is batch {i}. Files of all batches: {manifest}. "
            "For interfaces / calls / shared state changed in this batch, read the other end in other batches' files from the repo (cross-batch incompatibilities must be reported too); "
            "report problems only for this batch's changes)")
        task = AgentTask(name="dev-review", prompt=PROMPT.format(scope=sc, diff=diff_text), expect="json",
                         required_keys=("verdict", "findings"), tools="read", cwd=root,
                         tier="review")
        res = run_agent_fn(task, chain=chain)
        batch_notes = fallback_notes(res)
        fallbacks += [x for x in batch_notes if x not in fallbacks]
        tag = "" if len(batches) == 1 else f" (batch {i}/{len(batches)}; any batch failing = the whole run doesn't count)"
        if not res.ok:
            why = f"all three tiers failed to review{tag}: {res.summary()}; reasons: {'; '.join(batch_notes + [x for x in fallbacks if x not in batch_notes])[:600]}"
            return Verdict(False, detail=why + _mark_unreviewed(root, blobs, why), fallbacks=fallbacks), None
        data = res.data or {}
        bad = _bad_output(data)
        if bad:
            return Verdict(False, detail=(bad + tag)[:300], fallbacks=fallbacks), None
        raw_findings += data["findings"]
        verdicts.append(data["verdict"])
        backends.append(res.backend)
    raw_verdict = "concerns" if "concerns" in verdicts else "pass"
    detail = raw_verdict + (f" (fully reviewed in {len(batches)} batches)" if len(batches) > 1 else "")
    if truncated:
        detail += " (diff over the cap and truncated — these files don't count as reviewed yet; debt still recorded; no round"
        detail += (": if old blockers are over the cap even from their own base, fully re-review the other blockers with `--base <a later start>` to count a round"
                   if snapshot and not staged_mode else "")
        detail += f"; {over})"
    uniq = list(dict.fromkeys(backends))
    v = Verdict(True, backend="+".join(uniq), findings=raw_findings, detail=detail, fallbacks=fallbacks,
                model="+".join(dict.fromkeys(m for b in uniq if (m := reviewer_model(b)))))
    path = save_record(root, blobs, v, truncated=truncated) if blobs else None
    # only non-staged, untruncated re-reviews clear old blockers, and only those covered (`covered`); staged / truncated only append
    before = [x for x in _read_state(root).get("blockers", []) if isinstance(x, dict)]
    moved = _rev(root, "HEAD") != head0
    seg = segment_base(root) if truncated and not staged_mode else ""
    cut = (f" (start isn't this segment's start: `bin/gideon-dev review --base {seg[:12]}` reviews only this segment)"
           if seg and _rev(root, base) != seg else "")     # after a rebase, old blockers pull the default start earlier and mix in others' commits
    run_note = ("staged review doesn't count (run review without --base after committing)" if staged_mode else
                "diff over the cap, truncated, doesn't count" + cut + "; " + over if truncated else
                "HEAD changed during review, doesn't count (commit after reviewing)" if moved else
                "deletions after old blockers unreadable, doesn't count" if not deletions_ok else whole_segment_problem(root, base))
    update_state(root, blobs, raw_findings, full=not staged_mode and not truncated and not moved and deletions_ok,
                 head=head0, only=snapshot, no_code=no_code, also=extra_bases, attached=deletions_ok,
                 base="" if staged_mode else base, staged=staged_mode,
                 # only a full re-review counts as a round: truncation / HEAD moving during review / unreadable deletions after old blockers don't;
                 # blockers present at review start neither cleared nor re-reported (not covered) don't either — judged in update_state
                 count_round=not truncated and not moved and deletions_ok,
                 # full re-review count: reviewing this whole segment (not staged, not truncated, HEAD unmoved, start no later than the segment start) adds 1,
                 # regardless of recognizing old blockers (unreachable old bases after rebase, the model rewording); defer / done use max(rounds, runs)
                 count_run=not run_note, run_note=run_note)
    if not staged_mode and any(x in before for x in _read_state(root).get("blockers", [])):
        v.detail = detail + " (some blockers still not covered by this run: base must be no later than each one's review base; the default review picks it automatically)"
    return v, path


def _bad_output(data: dict) -> str:
    """Model output invalid -> reason (non-empty); valid -> "", with severity normalized to lowercase."""
    raw_findings = data.get("findings")
    if not isinstance(raw_findings, list) or any(not isinstance(f, dict) for f in raw_findings):
        # Not "degrade to an empty list and call it reviewed": a malformed findings shape (model format drift) means the output
        # can't be trusted — not saved, not counted as coverage, debt stays, treated like all tiers failing (the old code quietly
        # turned "model output broken" into "reviewed, no problems", wiping real debt).
        return f"model output malformed (findings must be an array of dicts): {raw_findings!r}"[:300]
    bad_sev = [f for f in raw_findings if str(f.get("severity", "")).strip().lower() not in SEVERITIES]
    if bad_sev:
        # severity missing / not in high|medium|low: severity decides release, so malformed counts as failure and isn't saved (same as a bad findings shape)
        return f"model output malformed (each finding needs severity=high|medium|low): {bad_sev!r}"[:300]
    if data.get("verdict") not in ("pass", "concerns"):
        return f"malformed verdict: {data.get('verdict')!r}"
    for f in raw_findings:
        f["severity"] = str(f["severity"]).strip().lower()
    return ""


def batch_manifest(batches: list[str]) -> str:
    """Which files each batch changes (paths only), included in every batch prompt so the model knows where the other end lives across batches."""
    out = []
    for k, b in enumerate(batches, 1):
        paths = list(dict.fromkeys(m[2] for m in re.finditer(r"(?m)^diff --git a/(\S+) b/(\S+)$", b)))
        paths += [p for p in dict.fromkeys(re.findall(r"(?m)^--- (\S+?) \(relative to [0-9a-f]{9}", b)) if p not in paths]
        out.append(f"batch {k} " + (", ".join(paths) or "(no file header: continuation of the previous batch)"))
    text = ";".join(out)
    raw = text.encode()
    if len(raw) <= MANIFEST_MAX:
        return text
    return raw[:MANIFEST_MAX].decode(errors="ignore") + "… (list too long, truncated; search the repo for the other end of cross-batch changes)"


def _split_unit(text: str, limit: int, oversize: int = 0) -> list[str] | None:
    """Split one file's diff (or one attachment) into chunks <= limit: whole hunks first; a single hunk over the limit is
    split by line (continuation chunks repeat the file header + hunk header + a continuation marker so the model knows
    which file and where). Line splitting is only allowed for pure-addition or pure-deletion hunks (e.g. a big new file):
    mixed additions and deletions are one replacement, and splitting would leave no batch seeing both sides (what replaced
    a deleted check) -> unsplittable. One line plus headers over the limit / a mixed hunk over the limit = unsplittable: if with
    headers it is within `oversize` bytes it becomes a chunk of its own (only `--all-batches` passes it), otherwise -> None (fail closed: truncated review)."""
    if len(text) <= limit:
        return [text]
    lines = text.split("\n")
    first = next((i for i, ln in enumerate(lines) if _HUNK.match(ln)), None)
    head = lines[:first] if first is not None else lines[:1]
    groups: list[list[str]] = []
    for ln in lines[len(head):]:
        if _HUNK.match(ln) or not groups:
            groups.append([ln])
        else:
            groups[-1].append(ln)

    def size(xs: list[str]) -> int:
        return sum(len(x) + 1 for x in xs)
    hsize = size(head) + len(_CONT) + 1                  # continuation chunks have one extra marker line; reserve for it uniformly
    chunks: list[list[str]] = []
    cur: list[str] = []
    for g in groups:
        if hsize + size(cur) + size(g) <= limit:
            cur += g
            continue
        if cur:
            chunks.append(cur)
            cur = []
        if hsize + size(g) <= limit:
            cur = list(g)
            continue
        parts = _split_lines(g, hsize, limit)
        if parts is None:
            whole = head + ([_CONT] if chunks else []) + g
            if len("\n".join(whole).encode()) > oversize:
                return None
            chunks.append(list(g))                        # the whole hunk as its own chunk: the model sees both sides of the replacement at once
            continue
        chunks += parts[:-1]
        cur = parts[-1]
    if cur:
        chunks.append(cur)
    return ["\n".join(head + ([_CONT] if k else []) + c) for k, c in enumerate(chunks)]


def _split_lines(g: list[str], hsize: int, limit: int) -> list[list[str]] | None:
    """Split one over-limit hunk by line, continuation chunks repeating the hunk header; mixed additions and deletions (one replacement) / no line fitting after the hunk header → None."""
    def size(xs: list[str]) -> int:
        return sum(len(x) + 1 for x in xs)
    hh = g[:1] if _HUNK.match(g[0]) else []
    if {ln[:1] for ln in g[len(hh):]} >= {"-", "+"}:
        return None                                       # ⛔ never split
    part = list(g[:1])
    if hsize + size(part) > limit:
        return None
    parts: list[list[str]] = []
    for ln in g[1:]:
        if hsize + size(part) + len(ln) + 1 <= limit:
            part.append(ln)
            continue
        if len(part) <= len(hh):
            return None
        parts.append(part)
        part = hh + [ln]
        if hsize + size(part) > limit:
            return None
    return parts + [part]


def _split_all(code_diff: str, extra_parts: list[str]) -> list[str] | None:
    """The `--all-batches` split: no batch limit, an unsplittable single hunk ≤ `OVERSIZE_BYTES` becomes a batch of its own."""
    return split_batches(code_diff, extra_parts, max_batches=sys.maxsize, oversize=OVERSIZE_BYTES)


def _over_hint(full: list[str] | None) -> str:
    """What to do when truncated; full = the `_split_all` result (pass None if already truncated with --all-batches)."""
    if full is None:
        return f"a single hunk over {OVERSIZE_BYTES} bytes cannot be split, even `--all-batches` cannot review everything"
    return (f"do this: add `--all-batches` to `bin/gideon-dev review` (other arguments unchanged) to review all {len(full)} batches; only a successful run counts a round "
            "(many batches take long: run in the background, don't commit while it reviews)")


def split_batches(code_diff: str, extra_parts: list[str], limit: int | None = None,
                  max_batches: int | None = None, oversize: int = 0) -> list[str] | None:
    """Batch an over-cap diff by file: each batch <= limit (default `MAX_DIFF_CHARS`); a file that fits goes whole into one
    batch, larger files split by hunk (single hunks over the limit by line); old-blocker attachments (pieces of
    `unseen_deletions`) follow, batched the same way, with an explanatory line in front of batches containing them.
    Unsplittable or more than `max_batches` (default `MAX_BATCHES`) -> None (caller does a truncated review, no round).
    All batches together cover every original line (none dropped)."""
    limit = MAX_DIFF_CHARS if limit is None else limit
    max_batches = MAX_BATCHES if max_batches is None else max_batches
    units: list[tuple[str, bool]] = []
    for f in re.split(r"(?m)^(?=diff --git )", code_diff):
        if not f.strip():
            continue
        pieces = _split_unit(f.rstrip("\n"), limit, oversize)
        if pieces is None:
            return None
        units += [(x, False) for x in pieces]
    for e in extra_parts:
        pieces = _split_unit(e, limit - len(_EXTRA_HEAD) - 1, oversize - len(_EXTRA_HEAD.encode()) - 1)
        if pieces is None:
            return None
        units += [(x, True) for x in pieces]
    batches: list[str] = []
    cur: list[str] = []
    cur_len, has_extra = 0, False
    for text, is_extra in units:
        if cur and cur_len + len(text) + 1 + (len(_EXTRA_HEAD) + 1 if is_extra and not has_extra else 0) > limit:
            batches.append("\n".join(cur))
            cur, cur_len, has_extra = [], 0, False
        if is_extra and not has_extra:
            cur.append(_EXTRA_HEAD)
            cur_len += len(_EXTRA_HEAD) + 1
            has_extra = True
        cur.append(text)
        cur_len += len(text) + 1
    if cur:
        batches.append("\n".join(cur))
    return batches if len(batches) <= max_batches else None


# ---------------------------------------------------------------- severity-based release
# unfixed high/medium stored per branch; `gate_problem` is the shared rule for backlog done / dispatch.verify.

def _state_path(root: Path) -> Path:
    safe = current_branch(root).replace("/", "_")
    return root / REVIEW_DIR / f"{STATE_PREFIX}{safe}.json"


def _read_state(root: Path) -> dict:
    try:
        body = json.loads(_state_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


_held = threading.local()


@contextmanager
def state_lock(root: Path):
    """Exclusive lock for state read-modify-write: `update_state` / `defer_blockers` / `_mark_unreviewed` / `run`'s legacy
    back-computation all "read -> change -> write" under it, never overwriting blockers someone else just wrote with an old
    snapshot (interleaving `backlog defer` with concurrent reviews would lose new blockers / revive cleared ones). flock on
    a `.lock` file next to state (state's inode changes on every rename, so locking it is useless); re-entry from the same thread doesn't lock again (flock is per open file description; reopening in the same process would wait on itself)."""
    import fcntl
    p = _state_path(root)
    held = getattr(_held, "paths", None)
    if held is None:
        held = _held.paths = set()
    if str(p) in held:
        yield
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(f".{p.name}.lock"), "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        held.add(str(p))
        try:
            yield
        finally:
            held.discard(str(p))
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _write_state(root: Path, body: dict) -> None:
    p = _state_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def update_state(root: Path, blobs: dict[str, str], findings: list[dict], full: bool = True, base: str = "",
                 no_code: bool = False, attached: bool = False,
                 staged: bool = False, head: str = "", only: list[dict] | None = None,
                 also: list[str] | None = None, count_round: bool = False, count_run: bool = False,
                 run_note: str = "") -> None:
    """full=True: this is a non-staged, untruncated `base..HEAD` re-review; clear the old blockers it covers (`covered`);
    full=False (staged / truncated): keep all old ones, only append. New blockers record this run's base (staged review /
    no base given = HEAD at the time); later re-reviews judge coverage by it (no guessing "the segment start"; same before / after pushing to main, rebase, partial pushes)."""
    # head: HEAD at review start (passed by run; new blockers of a staged review use it as base even if commits happen meanwhile); only: may clear only these (the snapshot at start;
    # blockers added elsewhere during the review stay as they are — this prompt lacked their attachments)
    head = head or _rev(root, "HEAD")
    b = (_rev(root, base) if base else "") or head
    with state_lock(root):                      # read -> clear / append -> write under one lock; concurrent defer / re-reviews must not overwrite each other
        st = _read_state(root)
        old = [x for x in st.get("blockers", []) if isinstance(x, dict)]
        # issues already handed to follow-up items: if a re-review with another base reports the same one (file+summary+severity identical), keep the original link
        deferred = {(x.get("file"), x.get("summary"), x.get("severity")): x["deferred_to"]
                    for x in old if x.get("deferred_to")}
        old0 = list(old)
        if full:
            # legacy blockers recorded without a base: use the reflog branch point; without even a reflog = can't be cleared.
            # Never substitute an explicit --base: any later base would clear issues in earlier commits without anyone seeing them
            legacy = branch_start(root)
            reviewed = None if no_code else set(blobs)
            cache: dict = {}
            old = [x for x in old if (only is not None and x not in only) or not covered(root, b, reviewed, x, legacy, cache, attached)]
        new = [{"file": f.get("file", "?"), "summary": f.get("summary", ""), "severity": f["severity"], "base": b,
                **({"staged": True} if staged else {}), **({"also": list(also)} if also else {})}
               for f in findings if f.get("severity") in BLOCKING]
        low = [f for f in findings if f.get("severity") == "low"]
        # the dedup key includes base: the same issue reported again on a new base is recorded separately (the old one may be cleared first, the new one must stay)
        def key(x):
            return (x.get("file"), x.get("summary"), x.get("severity"), x.get("base"), bool(x.get("staged")),
                    tuple(x.get("also", [])))
        seen = {key(x) for x in old}
        new = [n for n in new if key(n) not in seen]
        dround = {(x.get("file"), x.get("summary"), x.get("severity")): x["deferred_round"]
                  for x in old0 if x.get("deferred_to") and isinstance(x.get("deferred_round"), int)}
        for n in new:
            k3 = (n["file"], n["summary"], n["severity"])
            if d := deferred.get(k3):
                n["deferred_to"] = d
                if k3 in dround:
                    n["deferred_round"] = dround[k3]
        rounds = _rounds(st, root)
        # start later than an old blocker, and reviewing that blocker from its own base would be truncated anyway (rebase mixed in other commits) -> doesn't block counting the round
        far: dict = {}
        excused = (lambda x: _unreviewable(root, b, x, far)) if base else None   # staged reviews (run passes base="") get no exemption
        if count_round and _covers_snapshot(old, only, findings, excused):
            rounds += 1
        runs = _runs(st) + (1 if count_run else 0)
        blockers = old + new
        rounds = _settle(blockers, rounds, max(rounds, runs))
        _write_state(root, {"ts": time.time(), "blockers": blockers, "low": len(low), "unreviewed": False,
                            "rounds": rounds, "runs": runs if _open_blocking(blockers) else 0,
                            "run_note": "" if count_run else run_note})
    if low:
        _record_low_debt(root, low)


def _settle(blockers: list[dict], rounds: int, stamp: int | None = None) -> int:
    """Decide the round count before writing state: no un-handed-off blockers = this segment is closed and rounds restart from 0
    (a long-reused branch can't let accumulated rounds hand off first-round blockers of new changes); handed-off ones
    record their round at handoff (`deferred_round` = `stamp`, default = rounds; callers pass `max(rounds, full runs)`: old links released by run count still count after a reset), and their release still holds."""
    if any(x.get("severity") in BLOCKING and not x.get("deferred_to") for x in blockers):
        return rounds
    for x in blockers:
        if x.get("deferred_to") and not isinstance(x.get("deferred_round"), int):
            x["deferred_round"] = rounds if stamp is None else stamp
    return 0


def _covers_snapshot(left: list[dict], only: list[dict] | None, findings: list[dict], excused=None) -> bool:
    """Did this review cover every un-handed-off blocker present at start: either cleared (not in `left`) or reported again
    (same file+summary+severity = the model really saw it). Staged reviews don't clear old blockers, so only re-reporting
    counts as coverage. Handed-off ones aren't required (requiring them would mean index-only reviews of the next segment
    never count a round). Ones where `excused(x)` is true aren't required either (`_unreviewable`: unreachable this time,
    and any review reaching it must be truncated — a full round could never happen)."""
    seen = {(f.get("file", "?"), f.get("summary", ""), f.get("severity")) for f in findings}
    return all(x not in left or (x.get("file"), x.get("summary"), x.get("severity")) in seen
               or (excused is not None and excused(x))
               for x in (only or []) if x.get("severity") in BLOCKING and not x.get("deferred_to"))


def _unreviewable(root: Path, base: str, blk: dict, cache: dict) -> bool:
    """For round counting: this `base..HEAD` (non-staged) can't reach this blocker (base isn't an ancestor of all its
    base / also, so `covered` is necessarily false), the start is no later than this segment's start (`segment_start`),
    **and** the code diff from the tightest covering start (common ancestor of its base / also) to HEAD can't be fully
    reviewed either (over `MAX_DIFF_CHARS` and unsplittable / more than `MAX_BATCHES` batches) — from any start it can
    only be reviewed truncated (truncation doesn't count), so requiring coverage would freeze the round count forever.
    Typical: a rebase after the old blocker mixing in other items' commits already on main. Never relax "reachable but not
    cleared" (the model really didn't see it / the problem remains); unreadable git = no exemption (fail closed)."""
    try:
        legacy = _cached(cache, "legacy", branch_start, root)
        base_rev = _rev(root, base)
        xbs = [_rev(root, x) for x in [_blocker_base(blk, legacy), *blk.get("also", [])]]
        if not base_rev or not xbs or not all(xbs):
            return False
        if all(_is_ancestor(root, base_rev, x) for x in xbs):
            return False                # reachable this time: not cleared means not covered; no round as before
        seg = _cached(cache, "segment", segment_start, root)
        if not seg or not _is_ancestor(root, base_rev, seg):
            return False                # start later than this segment's start (reviewing only the last small change) doesn't count: prevents farming rounds with small diffs
        # tightest covering start = common ancestor of its base / also (never merge in HEAD: after a rebase, when base isn't on HEAD's history,
        # `git diff base..HEAD` compares two trees directly and may be short)
        tight = xbs[0] if len(set(xbs)) == 1 else _run_git(root, "merge-base", "--octopus", *xbs).strip()
        if not tight:
            return False
        # changes in earlier ancestors may cancel out and end up closer to HEAD: only when the tightest start and its nearest ANCESTOR_PROBE ancestors all exceed the cap is it unreviewable
        probe = _run_git(root, "rev-list", f"--max-count={ANCESTOR_PROBE + 1}", tight).split()
        return bool(probe) and all(not _cached(cache, ("whole", a), _whole_reviewable, root, a) for a in probe)
    except subprocess.CalledProcessError:
        return False


_ONTO = re.compile(r"^(?:pull --rebase|rebase)[^:]*\(finish\): \S+ onto ([0-9a-f]{40})$")
_FF = re.compile(r"^(?:merge|pull)\b[^:]*: Fast-forward$")


def segment_start(root: Path, upstream: str = "origin/main") -> str:
    """Start of this segment of work: the latest "branch: Created from / Reset to" (that entry's sha), "rebase / pull
    --rebase (finish): … onto <sha>" (the onto), or "merge / pull …: Fast-forward" (that entry's sha = the fast-forwarded
    upstream tip; dispatch branches sync with `merge --ff-only origin/main` at start, like rebase onto) in the branch reflog.
    The ff entry requires the merged sha to be on `upstream` (upstream commits only; merging other local branches /
    unreadable upstream doesn't count), **and** a valid start before it (older reflog). Own commits on the branch before
    the ff (incl. rebase replays) are accepted, but they must already be on `upstream` (otherwise the start would be
    empty and the round count frozen forever) — old blockers on them are exempt from round counting only if "even from
    their own base the review can't be complete"; the exemption doesn't clear them, and they still have to be deferred
    to follow-up items after the full rounds. ff not satisfied = empty string (fail closed; never fall back to older
    entries). Must be an ancestor of HEAD; unreadable = empty string. Iterates from old to new (no recursion: thousands of consecutive ff syncs won't blow the stack)."""
    branch = current_branch(root)
    if branch == "HEAD":
        return ""
    try:
        out = _run_git(root, "reflog", "show", "--format=%H%x09%gs", f"refs/heads/{branch}")
    except subprocess.CalledProcessError:
        return ""
    entries = [(sha.strip(), subj) for sha, _, subj in (ln.partition("\t") for ln in out.splitlines())]
    up = _rev(root, upstream)
    nearest: str | None = None          # the latest start-like result among entries older than the current one (None = none; "" = present but invalid)
    for i in range(len(entries) - 1, -1, -1):
        sha, subj = entries[i]
        res: str | None = None
        if subj.startswith(("branch: Created from", "branch: Reset to")):
            res = sha
        elif m := _ONTO.match(subj):
            res = m[1]
        elif _FF.match(subj):
            pre_tip = entries[i + 1][0] if i + 1 < len(entries) else ""
            if not up or not _is_ancestor(root, sha, up):
                res = ""                # merged commits aren't all upstream / upstream unreadable
            elif not nearest or not pre_tip or not _is_ancestor(root, nearest, pre_tip):
                res = ""                # no valid segment start before / it isn't on the pre-ff history (reset to an unrelated history in between)
            elif pre_tip != nearest and not _is_ancestor(root, pre_tip, up):
                res = ""                # the branch's own commits before the ff aren't all on upstream yet
            else:
                res = sha
        if res is not None:
            nearest = res
    start = nearest or ""
    return start if start and _is_ancestor(root, start, "HEAD") else ""


def _code_diff(root: Path, a: str) -> str:
    """Code-path-only diff body of `a..HEAD` (the same part `run` gives the model)."""
    paths = sorted(code_blobs(_blob_map(_run_git(root, "diff", f"{a}..HEAD", "--raw", "-M", "--no-abbrev"))))
    return _run_git(root, "diff", f"{a}..HEAD", "--", *paths) if paths else ""


def _code_diff_len(root: Path, a: str) -> int:
    return len(_code_diff(root, a))


def _whole_reviewable(root: Path, a: str) -> bool:
    """Reviewing from a can be complete (within the cap, or fully reviewable in `split_batches` batches). Includes the
    old-blocker attachment that review would carry (`unseen_deletions(a)`); unreadable attachment raises CalledProcessError (caller = no exemption)."""
    text = _code_diff(root, a)
    extra = unseen_deletions(root, a, parts=True)
    total = len(text) + sum(len(x) + 1 for x in extra) + (len(_EXTRA_HEAD) + 2 if extra else 0)
    return total <= MAX_DIFF_CHARS or split_batches(text, extra) is not None


def _other_debts(bl, title: str) -> list[str]:
    """Debt is recorded per branch: ⛔ never merge into another branch's debt item."""
    return [x.id for x in bl.items() if x.title.startswith(DEBT_TITLE_PREFIX) and x.title != title]


def _record_low_debt(root: Path, low: list[dict]) -> None:
    """low severity -> a debt backlog item (existing mechanism: same title appends). Never blocks."""
    try:
        from . import backlog as B
        title = f"{DEBT_TITLE_PREFIX}{current_branch(root)}"
        note = "dev-review low severity (recorded as debt, revisit later): " + "; ".join(
            f"{f.get('file', '?')}:{f.get('summary', '')}" for f in low)
        bl = B.Backlog(root)
        ex = next((it for it in bl.items() if it.title == title and it.status in B.ACTIVE), None)
        if ex is None:
            from ..coord import filing
            filing.file(bl, title, kind="chore", priority="P3", expert="gideon-dev", notes=note,
                        exclude=_other_debts(bl, title),
                        acceptance=["go through the low issues in notes: fix them or decide not to, then close"])
        else:
            bl.transition(ex.id, "note", note)
    except Exception:  # noqa: BLE001 — failing to record debt doesn't affect the review verdict
        pass


def _mark_unreviewed(root: Path, blobs: dict[str, str], why: str) -> str:
    """All tiers unavailable: don't block; mark unreviewed + debt + push to dev.session."""
    try:
        with state_lock(root):
            st = _read_state(root)
            _write_state(root, {"ts": time.time(), "blockers": st.get("blockers", []), "rounds": _rounds(st, root),
                                "runs": _runs(st), "run_note": "all three tiers failed to review, doesn't count",
                                "unreviewed": True, "why": why[:200]})
    except OSError:
        pass
    msgs = [record_debt(root, sorted(blobs), keys=blobs)]
    try:
        from .relay import push_passive
        err = push_passive("dev-review: all tiers unavailable", f"code changes on branch {current_branch(root)} unreviewed (debt recorded): {why[:300]}")
        msgs.append("pushed to the owner" if not err else f"push failed: {err}")
    except Exception as e:  # noqa: BLE001
        msgs.append(f"push failed: {str(e)[:100]}")
    return " (marked \"unreviewed\"; " + "; ".join(m for m in msgs if m) + ")"


def _rounds(st: dict, root: Path | None = None) -> int:
    """How many adversarial review rounds this branch completed (only valid model verdicts count; failed / no-code runs
    don't). state without a `rounds` key (written before that key existed) -> back-computed from saved records
    (`legacy_rounds`); with the key, the key wins (the back-computed value is merged in on the first state write)."""
    if "rounds" not in st and st and root is not None:
        return legacy_rounds(root, st)
    n = st.get("rounds", 0)
    return n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0


def _runs(st: dict) -> int:
    """How many "full re-reviews" this segment had (`run_note` empty in `run`): reviewing the whole segment counts, without recognizing old blockers.
    No key (legacy state) = 0 — can only undercount (defer / done still use `_rounds`); never back-computed."""
    n = st.get("runs", 0)
    return n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0


def _eff_rounds(st: dict, root: Path | None = None) -> int:
    """Rounds accepted by defer / done = max(counted re-review rounds, full re-review runs) (design decision: issues left after
    round 3 may be handed to follow-up items and closed out, even when the machine only recognizes 2 rounds)."""
    return max(_rounds(st, root), _runs(st))


def _open_blocking(blockers: list[dict]) -> bool:
    """Any un-handed-off high/medium left (none = this segment closes; rounds / runs reset; same as `_settle`)."""
    return any(x.get("severity") in BLOCKING and not x.get("deferred_to") for x in blockers)


def segment_base(root: Path) -> str:
    """Start of this segment of work: `segment_start` (latest branch point / rebase onto / ff sync point in the reflog),
    falling back to `branch_start`, then to the merge-base with origin/main; none = ""."""
    seg = segment_start(root) or branch_start(root)
    if not seg:
        try:
            seg = merge_base_with_main(root)
        except subprocess.CalledProcessError:
            seg = ""
    return seg


def whole_segment_problem(root: Path, base: str) -> str:
    """Does this `base..HEAD` re-review cover this whole segment -> reason it doesn't (empty = it does). Segment start per
    `segment_base`. base = segment start: counts. base later than the segment start (only reviewing the last small change,
    `--base HEAD~1`): doesn't. base earlier than the segment start (old blockers after a rebase pull the default start
    earlier): counts only if "code files changed elsewhere between base..segment start" and "code files changed in this
    segment" are disjoint — if they intersect, this segment may have reverted such a change to base, invisible in `base..HEAD`; the non-counting case suggests `--base <segment start>`."""
    seg = segment_base(root)
    b = _rev(root, base) if base else ""
    if not seg or not b:
        return "this segment's start is undecidable, doesn't count (run review without --base)"
    redo = f"rerun `bin/gideon-dev review --base {seg[:12]}`"
    if b == seg:
        return ""
    if not _is_ancestor(root, b, seg):
        return f"start {b[:8]} is later than this segment's start {seg[:8]}; the whole segment wasn't reviewed, doesn't count ({redo})"
    try:
        # only code files (those are what's reviewed; files like progress.md often change on both sides and would never count)
        upstream = {f for f in _run_git(root, "diff", "--name-only", "--no-renames", b, seg).split("\n") if _is_code_path(f)}
        mine = {f for f in _run_git(root, "diff", "--name-only", "--no-renames", seg, "HEAD").split("\n") if _is_code_path(f)}
    except subprocess.CalledProcessError:
        return f"can't read which files changed between start {b[:8]} and this segment's start, doesn't count ({redo})"
    if both := sorted(upstream & mine):
        return (f"start {b[:8]} is earlier than this segment's start {seg[:8]}, and {', '.join(both[:3])} changed in this segment was also changed elsewhere in between"
                f"{' etc.' if len(both) > 3 else ''}; the whole diff can't show this segment's changes, doesn't count ({redo})")
    return ""


def _branch_code_keys(root: Path) -> set[tuple[str, str]]:
    """Code files `(path, mode:sha)` appearing in **every commit** of this branch (reflog branch point, or the default start
    if unreadable)..HEAD, plus the current index; start undecidable = empty set. Per commit (not just endpoints), so
    intermediate versions reviewed in earlier rounds are recognized; `--first-parent` walks only this branch's own commits (not other branches merged in); merge commits use `--cc` for conflict-resolved versions."""
    try:
        base = branch_start(root) or default_base(root)
        if not base:
            return set()
        raw = _run_git(root, "log", "--first-parent", "--cc", "--raw", "-M", "--no-abbrev", "--format=", f"{base}..HEAD")
        keys: set[tuple[str, str]] = set()
        for line in raw.splitlines():
            if line.startswith("::"):                # merge: `::<parent modes> <result mode> <parent shas> <result sha> <status>\t<path>`
                meta, _, path = line.partition("\t")
                f = meta.lstrip(":").split(" ")
                n = (len(f) - 1) // 2                # number of parents + 1 (result)
                if len(f) == 2 * n + 1 and _is_code_path(path) and set(f[2 * n - 1]) != {"0"}:
                    keys.add((path, f"{f[n - 1]}:{f[2 * n - 1]}"))
            else:                                    # line by line: _blob_map dedups by path; every version of the same path is needed
                keys |= set(code_blobs(_blob_map(line)).items())
        return keys | set(code_blobs(staged_blobs(root)).items())
    except subprocess.CalledProcessError:
        return set()


def legacy_rounds(root: Path, st: dict) -> int:
    """Round count of legacy state (no `rounds` key) = number of valid review records in `.rules-gate/review/` (rules in
    dev-review.md, "rounds of legacy state"). Valid = top level is an object, not truncated, verdict starts with pass /
    concerns, findings is an array, ts no later than state's ts, and **every** `path -> mode:sha` in files is the content
    of some commit on this branch (or the current index) (path-only / a single match isn't enough: records of the same
    paths / shared files reviewed on other branches in the same worktree don't count). The same diff reviewed twice
    saves one record (file name = content digest) -> can only undercount; branch range undecidable = 0 (fail closed)."""
    d = root / REVIEW_DIR
    st_ts = st.get("ts")
    if not d.is_dir() or not isinstance(st_ts, (int, float)):
        return 0
    keys = _branch_code_keys(root)
    if not keys:
        return 0
    n = 0
    for f in sorted(d.glob("*.json")):
        try:                                      # state-*.json has no verdict and is naturally excluded below
            body = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(body, dict) or body.get("truncated"):
            continue
        verdict, files, ts = body.get("verdict"), body.get("files"), body.get("ts")
        if not (isinstance(verdict, str) and verdict.startswith(("pass", "concerns"))):
            continue
        if not isinstance(body.get("findings"), list) or not isinstance(files, dict) \
                or not isinstance(ts, (int, float)) or ts > st_ts:
            continue
        if files and all((p, k) in keys for p, k in files.items()):
            n += 1
    return n


def _backlog_status(root: Path):
    """Backlog id -> status, from the source of truth only (`read_back`: DB mode queries the DB directly; never falls back to
    a possibly stale local cache / optimistic outbox view); unreadable (DB unreachable, id missing) = None, never released."""
    from . import backlog as B
    try:
        bl = B.Backlog(root)
    except _READ_ERRS:  # can't even open the DB = release nothing
        return lambda item_id: None

    def status_of(item_id: str):
        try:
            it = bl.read_back(item_id)
        except _READ_ERRS:  # unreadable = not released
            return None
        return it.status if it is not None else None
    return status_of


def _blocking(st: dict) -> list[dict]:
    return [b for b in st.get("blockers", []) if isinstance(b, dict) and b.get("severity") in BLOCKING]


def _split(root: Path, status_of=None) -> tuple[list[dict], list[dict], int]:
    """(still-blocking blockers, released blockers, re-review rounds). Released = follow-up item registered + that item
    still open/doing/blocked + the branch re-reviewed `DEFER_MIN_ROUNDS` rounds. Follow-up done / dropped / unreadable -> blocks as before."""
    st = _read_state(root)
    blockers, rounds = _blocking(st), _eff_rounds(st, root)
    ids = {b["deferred_to"] for b in blockers if isinstance(b.get("deferred_to"), str) and b["deferred_to"]}
    ok: dict = {}
    if ids:
        from .backlog import ACTIVE
        status_of = status_of or _backlog_status(root)
        def alive(d: str) -> bool:
            try:
                return status_of(d) in ACTIVE
            except _READ_ERRS:  # unreadable = not released (never let the exception reach gate_problem's "don't block" fallback)
                return False
        ok = {d: alive(d) for d in ids}
    keep = [b for b in blockers if not (ok.get(b.get("deferred_to")) and _defer_round(b, rounds) >= DEFER_MIN_ROUNDS)]
    return keep, [b for b in blockers if b not in keep], rounds


def _defer_round(b: dict, rounds: int) -> int:
    """Which round this blocker was handed off after: `deferred_round` recorded by `backlog defer`; unrecorded (handed off before that field existed) = current rounds."""
    n = b.get("deferred_round")
    return n if isinstance(n, int) and not isinstance(n, bool) else rounds


def released(root: Path, status_of=None) -> tuple[list[dict], int]:
    """Blockers released via "registered follow-up item" and the re-review rounds (backlog done writes them into evidence)."""
    try:
        _, rel, rounds = _split(root, status_of)
    except _READ_ERRS:
        return [], 0
    return rel, max([rounds] + [_defer_round(b, rounds) for b in rel])   # after a reset, report the round at handoff


def release_note(rel: list[dict], rounds: int) -> str:
    rounds = max([rounds] + [_defer_round(b, rounds) for b in rel])
    return (f"dev-review released {len(rel)} after round {rounds} (follow-up items registered): " + "; ".join(
        f"[{b['severity']}] {b.get('file', '?')}:{b.get('summary', '')} → {b['deferred_to']}" for b in rel))


def gate_problem(root: Path, status_of=None) -> str:
    """Unfixed, unreleased high/medium left -> non-empty reason (done refused); cleared only when a re-review has no high/medium. Unreviewed doesn't block.
    Blockers handed to follow-up items (`backlog defer`) after 3 re-review rounds are released; rule in `_split`."""
    try:
        blockers, _, rounds = _split(root, status_of)
    except Exception:  # noqa: BLE001
        return ""
    return _problem_text(blockers, rounds, _read_state(root).get("run_note") or "")


def _problem_text(blockers: list[dict], rounds: int, run_note: str = "") -> str:
    if not blockers:
        return ""
    lines = "; ".join(f"[{b['severity']}] {b.get('file', '?')}:{b.get('summary', '')}"
                      + (f" (link to {b['deferred_to']} not effective)" if b.get("deferred_to") else "") for b in blockers[:8])
    tail = (f". Re-reviewed {rounds} rounds (only after {DEFER_MIN_ROUNDS} rounds can unfixable ones be registered as follow-up items and released"
            + (f"; last run didn't count: {run_note}" if run_note else "") + ")" if rounds < DEFER_MIN_ROUNDS else
            f". Re-reviewed {rounds} rounds: record the rest as follow-up items with `bin/gideon-dev backlog add`, then"
            " link them with `bin/gideon-dev backlog defer <follow-up id> --blocker <n|all>` to release (never hand-edit .rules-gate)")
    return (f"dev-review still has {len(blockers)} unfixed high/medium: {lines}. "
            "After fixing, rerun `bin/gideon-dev review` (by default from a start covering every blocker; if a file was reverted to an earlier version the default can't clear it, "
            "use `--base <that blocker's base>`); released only with no high/medium" + tail)


def branch_item(root: Path) -> str:
    """Backlog id for dispatch branch `dispatch/<item id>`; other branch names = ""."""
    m = re.fullmatch(r"dispatch/(bl-[0-9a-f]{8})", current_branch(root))
    return m.group(1) if m else ""


def _ident(b: dict) -> tuple:
    return (b.get("file"), b.get("summary"), b.get("severity"), b.get("base"), bool(b.get("staged")))


def defer_blockers(root: Path, followup: str, which: str, status_of=None, apply: bool = True,
                   expect: list[dict] | None = None) -> list[dict]:
    """Link this branch's blockers (`which` = comma-separated 1-based numbers, or all) to follow-up item `followup`.
    Registered only after `DEFER_MIN_ROUNDS` re-review rounds, with the follow-up existing and not done / dropped, and not
    this branch's own item; otherwise raises ValueError without writing. apply=False only validates and returns the
    blockers that would be linked (the CLI notes the follow-up first, then really writes the link); expect = blockers
    returned by that validation: if the numbers now point elsewhere (a re-review changed the list), refuse — never link issues not in the note.

    Rounds are per branch, not per blocker (deliberately): the rule is "issues **newly reported** after round 3 become
    follow-up items"; counting per blocker would make every new issue after round 3 ride along another 3 rounds — the
    very deadlock to remove. But only full re-reviews count, and the count resets when no un-handed-off blockers remain (see `update_state`), so "branch" effectively means "this segment of work"."""
    with state_lock(root):                      # validate + change links + write under one lock
        return _defer_locked(root, followup, which, status_of, apply, expect)


def _defer_locked(root: Path, followup: str, which: str, status_of, apply: bool,
                  expect: list[dict] | None) -> list[dict]:
    from .backlog import ACTIVE
    st = _read_state(root)
    rounds = _eff_rounds(st, root)
    note = st.get("run_note") or ""
    too_few = (f"this branch has only {rounds} re-review rounds; blockers can be handed to follow-up items after {DEFER_MIN_ROUNDS}"
               + (f" (last run didn't count: {note})" if note else "") +
               ". Right path: fix and commit what you can, then run `bin/gideon-dev review` (without --base or "
               f"`--base {(segment_base(root) or '<this segment start>')[:12]}`, not reviewing the index, no commits during review = only reviewing this whole segment"
               f" counts); after {DEFER_MIN_ROUNDS} rounds record the unfixable ones one by one with `bin/gideon-dev backlog add`, then defer")
    # ones already handed off after full rounds (`deferred_round`) may be relinked to another follow-up: after the original is done / dropped, a reset round count doesn't deadlock
    if rounds < DEFER_MIN_ROUNDS and not any(_defer_round(b, rounds) >= DEFER_MIN_ROUNDS for b in _blocking(st)):
        raise ValueError(too_few)
    if followup == branch_item(root):
        raise ValueError(f"{followup} is the very item this branch is working on: leftovers must go to a **different** follow-up item (backlog add first)")
    try:
        status = (status_of or _backlog_status(root))(followup)
    except _READ_ERRS:  # unreadable = not registered
        status = None
    if status not in ACTIVE:
        raise ValueError(f"follow-up item {followup} {'unreadable' if status is None else 'already ' + status}: needs one that exists and isn't done / dropped")
    blocking = _blocking(st)
    if not blocking:
        raise ValueError("this branch has no unfixed high/medium")
    if which.strip() == "all":
        picked = list(range(len(blocking)))
    else:
        try:
            picked = sorted({int(x) - 1 for x in which.split(",") if x.strip()})
        except ValueError:
            raise ValueError(f"--blocker takes comma-separated numbers (from 1) or all: {which!r}") from None
        if not picked or any(i < 0 or i >= len(blocking) for i in picked):
            raise ValueError(f"--blocker number out of range (1..{len(blocking)}): {which!r}")
    if any(_defer_round(blocking[i], rounds) < DEFER_MIN_ROUNDS for i in picked):
        raise ValueError(too_few)
    if not apply:
        return [dict(blocking[i]) for i in picked]
    if expect is not None and [_ident(blocking[i]) for i in picked] != [_ident(b) for b in expect]:
        raise ValueError("the blocker list changed after validation (a re-review meanwhile?): rerun `backlog defer` to see the latest numbers")
    for i in picked:
        blocking[i]["deferred_to"] = followup     # the same dict object lives in st["blockers"]; changed in place
        blocking[i]["deferred_round"] = max(rounds, _defer_round(blocking[i], rounds))   # release still holds after a reset
    st["rounds"] = _settle(st.get("blockers", []), _rounds(st, root), rounds)   # the back-computed legacy value is persisted here too
    if not _open_blocking(st.get("blockers", [])):
        st["runs"] = 0                            # this segment closes: full re-review runs reset together with rounds
    _write_state(root, st)
    return [blocking[i] for i in picked]


def list_blockers(root: Path) -> list[dict]:
    """Unfixed high/medium on the current branch (number = index + 1, used by `backlog defer --blocker`)."""
    return _blocking(_read_state(root))


def done_gate(root: Path, item_id: str = "", status_of=None) -> tuple[str, str]:
    """For `backlog done <item_id>`: (refusal reason, release note to append to evidence). Release status is queried once
    (block / release / note from one verdict). With releases: never link to this item itself; the progress.md section
    mentioning this item must mention every follow-up id (releases must be visible in progress); the release note is generated here, never relying on the session to remember."""
    try:
        keep, rel, rounds = _split(root, status_of or _backlog_status(root))
    except _READ_ERRS:  # same as gate_problem: a broken state doesn't block
        return "", ""
    if keep:
        return _problem_text(keep, rounds, _read_state(root).get("run_note") or ""), ""
    if not rel:
        return "", ""
    if item_id and any(b["deferred_to"] == item_id for b in rel):
        return f"the follow-up item linked to a dev-review blocker is {item_id} itself: nobody would take it over after done; link a different item", ""
    try:
        prog = (root / "progress.md").read_text(encoding="utf-8")
    except OSError:
        prog = ""
    secs = [x for x in re.split(r"(?m)^(?=## )", prog) if not item_id or item_id in x]
    missing = sorted({b["deferred_to"] for b in rel if not any(b["deferred_to"] in x for x in secs)})
    if missing:
        return (f"dev-review released {len(rel)} blockers via registered follow-up items, but this item's section in progress.md"
                f"{' (the ## section containing ' + item_id + ')' if item_id else ''} doesn't mention {', '.join(missing)} yet: "
                f"write \"leftovers after round {rounds} -> these items\", then done"), ""
    return "", release_note(rel, rounds)

# ---------------------------------------------------------------- review debt (called by commitgate)

def record_debt(root: Path, files: list[str], keys: dict[str, str] | None = None) -> str:
    """Code files without adversarial review -> create / extend a review-debt backlog item. Never blocks: if the backlog DB is unreachable only a warning is printed. Returns a hint (empty = nothing to say).

    The note stores `path@mode:sha` (not just names): when dispatch verification passes it deletes this item's branch
    (`dispatch.cleanup`), so the branch may be gone when the debt is handled — names alone can't reconstruct "which
    content exactly" went unreviewed; with the blob sha, as long as it's reachable from any branch / history (dispatch
    cleans up only after merging into origin/main, so blobs aren't lost), `git cat-file -p <sha>` always recovers it verbatim."""
    if not files:
        return ""
    from . import backlog as B
    title = f"{DEBT_TITLE_PREFIX}{current_branch(root)}"
    keys = keys if keys is not None else code_blobs(staged_blobs(root))   # recomputed to store concrete content keys (path@mode:sha) in the debt, not just names
    # Never truncate to the first 10: the cut ones would be neither in the note nor recorded anywhere, lost for good once
    # the branch is deleted (found by a real adversarial review run right after switching from "names only" to "path@sha").
    shown = [f"{p}@{keys.get(p, '?')}" for p in files]
    note = ("code files without adversarial review (bin/gideon-dev review) (path@mode:sha; after the branch is deleted, `git cat-file -p <sha>`"
           f" recovers the content): {', '.join(shown)}")
    from . import backlogdb as BD
    try:
        bl = B.Backlog(root)
        existing = next((it for it in bl.items() if it.title == title and it.status in B.ACTIVE), None)
        if existing is None:
            from ..coord import filing
            it = filing.file(bl, title, kind="chore", priority="P3", expert="gideon-dev", notes=note,
                             exclude=_other_debts(bl, title),
                             acceptance=["the branch may already be merged and deleted: the content of each path@mode:sha in notes can be"
                                         " recovered verbatim with `git cat-file -p <sha>`; close once reviewed (or reviewed again)"])
            return f"📝 review-debt item {it.id} recorded: {len(files)} files without adversarial review"
        bl.transition(existing.id, "note", note)
        return f"📝 review-debt item {existing.id}: appended {len(files)} unreviewed files"
    except (B.BacklogError, BD.DbError, OSError) as e:
        # Never block: failing to record debt (DB unreachable, broken local config, disk problems…) only prints a warning and
        # the commit completes; next commit records it again — debt landing a commit or two late isn't an incident; the commit-msg hook blowing up would be.
        return f"⚠ review debt not recorded (commit unaffected): {e}"
