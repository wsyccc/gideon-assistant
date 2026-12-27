# -*- coding: utf-8 -*-
"""Push trio (aligned with a sibling harness's `landedcheck` / `prepushlock` / `pushhold`):

    bin/gideon-dev landed [<rev>…] [--branch main] [--no-fetch] [--json]   # landing check: is the commit on origin/<branch>
    bin/gideon-dev push-hold set [<rev>] --reason '…'                        # commits the owner said "don't push yet": blocked by pre-push
    bin/gideon-dev push-hold clear <rev> --reason '…'                        # release (recorded)
    bin/gideon-dev push-hold list [--all]                                    # active holds (--all includes released history)
    bin/gideon-dev prepush                                                   # called by githooks/pre-push: env registry gate -> hold gate -> serial lock -> full suite
    bin/gideon-dev deploy env-check                                          # run the env registry gate alone (envreg.py)

## (1) landed: "delivered" = the commit is on origin, not "the push command returned 0"
Sessions share origin/main: someone else's push may carry your commit up (your push was rejected but the work is
delivered); conversely a push returning 0 may have pushed some other ref. The only criterion: after fetch,
`merge-base --is-ancestor <sha> origin/<branch>`. Three states that must never collapse into two: `landed` (rc 0) /
`not-landed` (rc 1, go push) / `unknown` (rc 2, undecidable — commit unknown locally, fetch failed, git error).
**unknown beats not-landed**: calling "undecidable" "not delivered" leads to a side-effecting "push again". An empty
list = unknown (checked nothing != all delivered). Dispatch verification uses the same rule (`Dispatcher.tree_problems`).

## (2) pre-push serial lock: sessions never run the full suite in parallel
Dispatch worktrees, the main session and the owner may all push on one machine, each pre-push running the full suite;
in parallel they fight over CPU, slow down and time out together. One flock per machine
(`<state dir>/prepush/prepush.lock`, shared by all worktrees / clones) must be held to run tests; later comers **queue**.
- Wait cap = `QUEUE_DEPTH × SUITE_WALL_S` (willing to queue behind 3 worst-case holders). Never use a constant shorter
  than one full run: measured elsewhere, a 120s wait < one run meant every waiter timed out into "run anyway" -> 5
  full suites in parallel, load 500.
- Still not acquired at the cap -> **no tests, push fails** (rc 75 = EX_TEMPFAIL); never degrade to running in
  parallel; the right path is to wait and push again.
- env `GIDEON_PREPUSH_LOCK_WAIT_S` changes the wait cap (clamped to [0, MAX_WAIT_S], invalid falls back to default,
  0 = don't wait); there is no switch to disable the lock.
- The holder card (pid / start time / dir / branch) is written to `prepush.holder.json` so waiters see whom they wait for.

## (3) push-hold: commits the owner said "don't push yet" must not be pushed away
`git push` pushes a branch, not "my change": another session pushing the same branch carries it along and git says nothing.
- Ledger `<git-common-dir>/gideon/push-holds.jsonl`: shared by **all worktrees** of the repo (dispatch worktrees see
  holds set in the main worktree), not inside the worktree (doesn't dirty status, can't be added to a commit).
  Append-only; the last op for a sha wins.
- set / clear both require a reason and record who (`user@host`) and when; clear is recorded, `list --all` shows who
  released it. No --force / env switch: the only paths are clear (with your name) or pushing just the prefix before the
  hold (the block message gives the computed command).
- Rule: would this push send it **newly** to the remote — it (or the same change after a rebase, recognized via
  `git patch-id --stable`) is within some ref's `remote..local` range -> blocked. Already on the remote / absent locally
  and no equivalent change in the range -> not blocked, with a note that the hold is stale.
  Patch-id matching is a Gideon addition: dispatch sessions push via `pull --rebase` then push; matching sha only would
  let a rebase silently void the hold.
- Undecidable (git error, unreadable ledger lines, unreadable ledger) -> **always block**; the only fail-open is a
  missing ledger file (nobody ever used it), with zero git calls.
- Holds are per machine: an unpushed commit exists only on the machine where it was made; other machines can't push it.

## (4) env registry gate (logic in `envreg.py`): pushes with unregistered new env keys are refused
Runs before the hold gate (cheapest, no lock needed). Rules, escape hatch and entry skeleton: see the `envreg.py` module docstring.

## (4.5) Gate self-hardening trio (logic in `gatecheck.py` + `enforcedrun.py`)
As cheap as the env registry gate and also run before the lock: exemption ratchet (`exemptions.py`), rule-strength
ratchet (`rulestrength.py`) and deliberate-violation fixture-list ratchet (`fixtures.py`) together (`gatecheck.check`).
The fourth leg — every `enforcement = machine` rule's `enforced_by` tests really ran this time (not skipped, not
uncollected) — needs the full suite's `--junitxml` result, so it is checked separately after the suite is green
(`enforcedrun.check`); a red suite already blocks the push. Details and trailer escape hatches: see each module docstring.

## (5) When red, report which tree it ran on + rerun a dirty tree in a clean copy
**Problem**: several sessions / the owner may share one worktree. When the full suite is red, nobody can tell whether
"the commits being pushed are broken" or "**uncommitted** WIP in the worktree (other changes, half-done work) made the
tests red" — the remedies differ completely but the logs look the same.
**Approach** (only after red; zero cost when green):
  1. First print **which tree this red run was on**: repo path, branch, short HEAD sha, dirty or not (`git status --porcelain`).
  2. Dirty worktree -> create a **clean copy of HEAD** (`git worktree add --detach`, in a **sibling dir** of the repo —
     creating it under `/tmp` was measured to make tests that derive paths from the repo's parent fail extra in that
     tree, adding a class of false positives) and run the same pytest as a diagnosis: clean copy green = the red came
     from uncommitted changes, not the commits being pushed; clean copy still red = the commits themselves are broken.
  **This is diagnosis only and never changes this push's verdict** (pushgate always judges by "the red actually
  produced in this worktree", never passing because "it looks like someone else's fault") — the diagnosis itself
  fails open (it must never swallow or rewrite the real red).
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

# ---------------------------------------------------------------- git

GitFn = Callable[..., tuple[int, str]]


def default_git(root: Path, *args: str, input: str | None = None) -> tuple[int, str]:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                       input=input, stdin=None if input is not None else subprocess.DEVNULL)
    return p.returncode, (p.stdout if p.returncode == 0 else p.stdout + p.stderr).strip()


def _short(sha: str) -> str:
    return sha[:12]


# ================================================================ ① landed

LANDED, NOT_LANDED, UNKNOWN = "landed", "not-landed", "unknown"
RC = {LANDED: 0, NOT_LANDED: 1, UNKNOWN: 2}


@dataclass(frozen=True)
class Landing:
    rev: str
    sha: str
    state: str
    why: str


def judge(rev: str, sha: str, *, fetch_error: str, ancestor_rc: int | None, ancestor_out: str, want: str) -> Landing:
    """Verdict for one commit. Order matters: unknown locally -> fetch failed -> is-ancestor error -> real verdict; the first three are UNKNOWN."""
    if not sha:
        return Landing(rev, "", UNKNOWN, f"commit {rev!r} not known locally (typo? in another repo / on another machine?)")
    if fetch_error:
        return Landing(rev, sha, UNKNOWN, f"could not fetch the remote's latest state, undecidable (local {want} may be stale): {fetch_error[:200]}")
    if ancestor_rc == 0:
        return Landing(rev, sha, LANDED, f"{want} has this commit — delivered, do NOT push again")
    if ancestor_rc == 1:
        return Landing(rev, sha, NOT_LANDED, f"{want} doesn't have this commit — go push")
    return Landing(rev, sha, UNKNOWN, f"`git merge-base --is-ancestor` undecidable: {(ancestor_out or '')[:200]}")


def overall(results: list[Landing]) -> str:
    """unknown beats not-landed, not-landed beats landed; empty list = unknown."""
    states = {r.state for r in results}
    if not results or UNKNOWN in states:
        return UNKNOWN
    return NOT_LANDED if NOT_LANDED in states else LANDED


def summary(results: list[Landing], want: str) -> str:
    """Final summary line that stands on its own (callers may `| tail -1`)."""
    o, n = overall(results), len(results)
    if o == LANDED:
        return f"✅ landed: {n}/{n} on {want} — work delivered, do NOT push again"
    if o == NOT_LANDED:
        miss = [_short(r.sha) for r in results if r.state == NOT_LANDED]
        return f"❌ not-landed: {len(miss)}/{n} not on {want} ({', '.join(miss)}) — go push; never use the push command's return code as the criterion"
    bad = [r.sha and _short(r.sha) or r.rev for r in results if r.state == UNKNOWN] or ["(no commits checked)"]
    return f"⚠ unknown: {len(bad)} undecidable ({', '.join(bad)}) — must NOT be treated as undelivered and re-pushed; fix the undecidability first"


def resolve(root: Path, rev: str, git: GitFn = default_git) -> str:
    rc, out = git(root, "rev-parse", "--verify", "-q", f"{rev}^{{commit}}")
    return out.strip() if rc == 0 and out.strip() else ""


def check_landed(root: Path, revs: list[str], *, remote: str = "origin", branch: str = "main",
                 fetch: bool = True, git: GitFn = default_git) -> list[Landing]:
    """Fetch once, judge each. Commits unknown locally are judged unknown before the fetch (fetching can't change that)."""
    want = f"{remote}/{branch}"
    shas = [(r, resolve(root, r, git)) for r in revs]
    fetch_error = ""
    if fetch and any(s for _, s in shas):
        rc, out = git(root, "fetch", "-q", remote)
        fetch_error = "" if rc == 0 else (out or f"rc={rc}")
    results = []
    for rev, sha in shas:
        arc, aout = (None, "")
        if sha and not fetch_error:
            arc, aout = git(root, "merge-base", "--is-ancestor", sha, want)
        results.append(judge(rev, sha, fetch_error=fetch_error, ancestor_rc=arc, ancestor_out=aout, want=want))
    return results


# ================================================================ (2) pre-push serial lock

RC_LOCK_BUSY = 75                 # EX_TEMPFAIL: not now, push again later; doesn't collide with pytest 1..5
QUEUE_DEPTH = 3                   # how many worst-case holders we're willing to queue behind
SUITE_WALL_S = 300.0              # worst-case duration of one full run (~35s exclusive on mac, several times that under CPU contention; generous margin)
MAX_WAIT_S = 2700.0               # hard cap: longer means the holder is abnormal and someone should look
WAIT_ENV = "GIDEON_PREPUSH_LOCK_WAIT_S"


def lock_dir() -> Path:
    from . import relay as R
    return R.state_root().parent / "prepush"


def wait_budget(env: dict | None = None) -> float:
    """Lock wait cap (seconds) = QUEUE_DEPTH × SUITE_WALL_S; an explicit env value wins, clamped to [0, MAX_WAIT_S]; invalid falls back to default."""
    default = min(MAX_WAIT_S, QUEUE_DEPTH * SUITE_WALL_S)
    raw = str((os.environ if env is None else env).get(WAIT_ENV) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    if v != v:                     # NaN
        return default
    return max(0.0, min(MAX_WAIT_S, v))


def _holder_desc(path: Path, now: float) -> str:
    try:
        h = json.loads(path.read_text(encoding="utf-8"))
        held = max(0, int(now - float(h["since"])))
        return f"pid {h.get('pid')} · {h.get('cwd')} ({h.get('branch') or '?'}) · running {held}s"
    except Exception:              # noqa: BLE001 an unreadable holder card doesn't affect queueing
        return "(holder card unreadable)"


@contextmanager
def prepush_lock(*, wait_s: float, cwd: str = "", branch: str = "", log=None,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, poll_s: float = 1.0,
                 report_every_s: float = 30.0) -> Iterator[tuple[bool, float, str]]:
    """Take this machine's pre-push lock -> yield (acquired?, waited, holder description). Returns False at the deadline; callers must NOT run anyway."""
    log = log or sys.stderr
    d = lock_dir()
    d.mkdir(parents=True, exist_ok=True)
    holder = d / "prepush.holder.json"
    fd = os.open(d / "prepush.lock", os.O_RDWR | os.O_CREAT, 0o644)
    t0, last_report, got, desc = clock(), None, False, ""
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except BlockingIOError:
                waited = clock() - t0
                desc = _holder_desc(holder, wall())
                if waited >= wait_s:
                    break
                if last_report is None or waited - last_report >= report_every_s:
                    last_report = waited
                    print(f"⏳ pre-push: another full test run is in progress on this machine, queueing (waited {waited:.0f}s / cap {wait_s:.0f}s): {desc}",
                          file=log, flush=True)
                sleep(min(poll_s, max(0.0, wait_s - waited)) or poll_s)
        waited = clock() - t0
        if got:
            holder.write_text(json.dumps({"pid": os.getpid(), "since": wall(), "cwd": cwd, "branch": branch,
                                          "host": socket.gethostname()}, ensure_ascii=False), encoding="utf-8")
        try:
            yield got, waited, desc
        finally:
            if got:
                try:
                    holder.unlink()
                except FileNotFoundError:
                    pass
    finally:
        os.close(fd)               # closing the fd releases the flock


def render_busy(waited: float, limit: float, desc: str) -> str:
    return (f"⛔ pre-push: waited {waited:.0f}s (cap {limit:.0f}s) without getting this machine's pre-push lock -> no tests, no push this round (rc {RC_LOCK_BUSY}).\n"
            f"   Waiting for: {desc or '(holder card unreadable)'}\n"
            "   Why not run in parallel: running anyway when the wait expires makes several full suites fight over one machine and get slower and slower (measured: 5 in parallel, load 500).\n"
            "   Right path: wait for it to finish, then push again; if the holder is truly stuck (pid not progressing) -> reap it, then push.\n"
            "   Never delete the lock file, and never --no-verify.")


# ================================================================ ③ push-hold

OP_HOLD, OP_RELEASE = "hold", "release"
RC_HELD, RC_UNDECIDABLE = 1, 3
REASON_MIN = 4
#: Placeholder reasons that are rejected (Chinese ones included: reasons may be written in Chinese).
_PLACEHOLDERS = {"n/a", "na", "none", "no", "-", "理由", "reason", "todo", "tbd", "xxx", "x", "无", "略", "skip"}


class HoldError(Exception):
    pass


def reason_ok(reason: str) -> bool:
    r = (reason or "").strip()
    return bool(r) and r.lower() not in _PLACEHOLDERS and len(r) >= REASON_MIN


def git_common_dir(root: Path, git: GitFn = default_git) -> Path | None:
    rc, out = git(root, "rev-parse", "--git-common-dir")
    if rc != 0 or not out.strip():
        return None
    p = Path(out.strip())
    return (p if p.is_absolute() else Path(root) / p).resolve()


def ledger_path(root: Path, git: GitFn = default_git) -> Path:
    gcd = git_common_dir(root, git)
    if gcd is None:
        raise HoldError(f"cannot compute the git common dir of {root} (not a git repo?)")
    return gcd / "gideon" / "push-holds.jsonl"


def parse_ledger(text: str) -> tuple[list[dict], list[tuple[int, str]]]:
    """-> (records, unreadable lines). Unreadable lines are never skipped silently: one may be a hold, so callers block on them."""
    recs, bad = [], []
    for i, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            bad.append((i, s[:120]))
            continue
        if not isinstance(rec, dict) or rec.get("op") not in (OP_HOLD, OP_RELEASE) \
                or not isinstance(rec.get("sha"), str) or not rec["sha"].strip():
            bad.append((i, s[:120]))
            continue
        recs.append(rec)
    return recs, bad


def active_holds(recs: list[dict]) -> dict[str, dict]:
    last: dict[str, dict] = {}
    for r in recs:
        last[r["sha"]] = r
    return {s: r for s, r in last.items() if r["op"] == OP_HOLD}


def read_ledger(path: Path) -> tuple[list[dict], list[tuple[int, str]], bool]:
    """-> (records, bad lines, file exists?); unreadable raises HoldError (callers fail closed)."""
    if not path.exists():
        return [], [], False
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise HoldError(f"cannot read the ledger {path}: {e}") from e
    recs, bad = parse_ledger(text)
    return recs, bad, True


def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:       # O_APPEND: one write per line; concurrent appends don't tear
        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _actor() -> tuple[str, str]:
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or "?"
    return user, socket.gethostname()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# only the commits' own changes: --no-walk doesn't walk ancestors; git log -p shows no diff for merges (patch-id meaningless)
_LOG_P = ("log", "--no-walk=unsorted", "--no-color", "-p", "--format=commit %H")


def patch_id(root: Path, sha: str, git: GitFn = default_git) -> str:
    """A commit's `git patch-id --stable` (unchanged by rebase); empty change / merge commit / not computable -> empty string."""
    rc, diff = git(root, *_LOG_P, sha)
    if rc != 0 or "\ndiff " not in "\n" + diff:
        return ""
    rc, out = git(root, "patch-id", "--stable", input=diff + "\n")
    return out.split()[0] if rc == 0 and out.strip() else ""


def hold_set(root: Path, rev: str, reason: str, git: GitFn = default_git) -> tuple[dict, bool]:
    """Set a hold -> (record, newly set?); an existing hold is not written again."""
    if not reason_ok(reason):
        raise HoldError(f"a real reason is required (>= {REASON_MIN} chars, placeholders don't count), e.g. --reason 'owner said hold off, wants to review first'")
    path = ledger_path(root, git)
    sha = resolve(root, rev, git)
    if not sha:
        raise HoldError(f"cannot resolve {rev!r} to a commit")
    recs, bad, _ = read_ledger(path)
    if bad:
        raise HoldError(f"ledger {path} line {bad[0][0]} is unreadable — fix the ledger first (every push is blocked meanwhile)")
    if sha in (act := active_holds(recs)):
        return act[sha], False
    _, subject = git(root, "log", "-1", "--format=%s", sha)
    user, host = _actor()
    rec = {"op": OP_HOLD, "sha": sha, "patch_id": patch_id(root, sha, git), "subject": subject.strip()[:200],
           "reason": reason.strip(), "by": f"{user}@{host}", "pid": os.getpid(), "ts": _now_iso()}
    _append(path, rec)
    return rec, True


def hold_clear(root: Path, rev: str, reason: str, git: GitFn = default_git) -> dict:
    """Release a hold (recorded). rev matches active hold sha prefixes first (the commit may have been rebased away), then rev-parse."""
    if not reason_ok(reason):
        raise HoldError(f"releasing a hold requires saying why it can be pushed now (>= {REASON_MIN} chars, placeholders don't count); recorded in the ledger under your name")
    path = ledger_path(root, git)
    recs, bad, _ = read_ledger(path)
    if bad:
        raise HoldError(f"ledger {path} line {bad[0][0]} is unreadable — fix the ledger first")
    act = active_holds(recs)
    hits = [s for s in act if rev and s.startswith(rev.lower())]
    if not hits and (sha := resolve(root, rev, git)) in act:
        hits = [sha]
    if len(hits) != 1:
        raise HoldError(f"{rev!r} matches no active hold" if not hits else f"{rev!r} matches several holds; use a longer sha")
    user, host = _actor()
    rec = {"op": OP_RELEASE, "sha": hits[0], "reason": reason.strip(), "by": f"{user}@{host}",
           "pid": os.getpid(), "ts": _now_iso()}
    _append(path, rec)
    return rec


def hold_list(root: Path, all_: bool = False, git: GitFn = default_git) -> tuple[list[dict], list[tuple[int, str]]]:
    recs, bad, _ = read_ledger(ledger_path(root, git))
    return (recs if all_ else list(active_holds(recs).values())), bad


def parse_ref_lines(text: str) -> list[tuple[str, str, str, str]]:
    """pre-push stdin: `<local_ref> <local_sha> <remote_ref> <remote_sha>`; deleting a ref (local all zeros) sends nothing, skipped."""
    out = []
    for line in (text or "").splitlines():
        p = line.split()
        if len(p) >= 4 and set(p[1]) != {"0"}:
            out.append((p[0], p[1], p[2], p[3]))
    return out


@dataclass
class GateResult:
    blocked: list[tuple[dict, str, str, str]] = field(default_factory=list)   # (hold, local ref, matched commit, remote ref)
    stale: list[tuple[dict, str]] = field(default_factory=list)               # (hold, why it is stale)
    undecidable: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)

    @property
    def rc(self) -> int:
        return RC_HELD if self.blocked else RC_UNDECIDABLE if self.undecidable else 0


def _range(root: Path, local: str, remote_sha: str, git: GitFn) -> list[str] | None:
    """Commits this ref would newly send (newest -> oldest); not computable -> None. Remote sha unknown locally / new branch -> fall back to --not --remotes."""
    if set(remote_sha) != {"0"} and git(root, "cat-file", "-e", f"{remote_sha}^{{commit}}")[0] == 0:
        rc, out = git(root, "rev-list", local, "--not", remote_sha)
    else:
        rc, out = git(root, "rev-list", local, "--not", "--remotes")
    return out.split() if rc == 0 else None


def _range_patch_ids(root: Path, commits: list[str], git: GitFn) -> dict[str, str] | None:
    """{patch-id: commit}; empty range -> {}; not computable -> None."""
    if not commits:
        return {}
    rc, diff = git(root, *_LOG_P, *commits)
    if rc != 0:
        return None
    if "\ndiff " not in "\n" + diff:
        return {}
    rc, out = git(root, "patch-id", "--stable", input=diff + "\n")
    if rc != 0:
        return None
    return {ln.split()[0]: ln.split()[1] for ln in out.splitlines() if len(ln.split()) == 2}


def _safe_tip(root: Path, local: str, remote_sha: str, carriers: list[str], git: GitFn) -> str:
    """Push only the part before the hold: on the first-parent chain (old -> new), the position just before the first one "carrying any matched commit"; none -> empty string."""
    base = remote_sha if set(remote_sha) != {"0"} and git(root, "cat-file", "-e", f"{remote_sha}^{{commit}}")[0] == 0 else ""
    args = ["rev-list", "--first-parent", "--reverse", local] + (["--not", base] if base else ["--not", "--remotes"])
    rc, out = git(root, *args)
    chain = out.split() if rc == 0 else []
    for i, c in enumerate(chain):
        for m in carriers:
            arc, _ = git(root, "merge-base", "--is-ancestor", m, c)
            if arc not in (0, 1):
                return ""
            if arc == 0:
                return chain[i - 1] if i > 0 else ""
    return ""


def gate(root: Path, ref_text: str, git: GitFn = default_git) -> GateResult:
    """pre-push hold verdict. No ledger -> pass with zero git calls (except the one reading git-common-dir)."""
    res = GateResult()
    try:
        path = ledger_path(root, git)
        recs, bad, exists = read_ledger(path)
    except HoldError as e:
        res.undecidable.append(str(e))
        return res
    if not exists:
        return res
    if bad:
        res.undecidable.append(f"ledger {path} has {len(bad)} unreadable lines (from line {bad[0][0]}); one may be a hold")
    holds = active_holds(recs)
    if not holds:
        return res
    # Blocking looks only at the range (would this push newly send it to this remote ref); being on "some" remote only
    # flags the hold as stale — never exempt on that: a hold pushed to a backup branch (origin/dispatch/x) would still be newly sent to main
    live = dict(holds)
    for sha, h in holds.items():
        if git(root, "cat-file", "-e", f"{sha}^{{commit}}")[0] == 0:
            rc, out = git(root, "rev-list", "-1", sha, "--not", "--remotes")
            if rc == 0 and not out.strip():
                res.stale.append((h, "it is already on some remote branch — if it's on main it can't be taken back; time to clear it"))
    pairs: dict[tuple[str, str], tuple[str, str]] = {}
    for lref, lsha, rref, rsha in parse_ref_lines(ref_text):
        pairs.setdefault((lsha, rsha), (lref, rref))
    hit_any: set[str] = set()
    for (lsha, rsha), (lref, rref) in pairs.items():
        commits = _range(root, lsha, rsha, git)
        if commits is None:
            res.undecidable.append(f"cannot compute which commits {lref} would push")
            continue
        cs = set(commits)
        pids = None
        carriers = []
        for sha, h in live.items():
            hit = sha if sha in cs else ""
            if not hit and h.get("patch_id"):
                if pids is None:
                    pids = _range_patch_ids(root, commits, git)
                if pids is None:
                    res.undecidable.append(f"cannot compute patch-ids for the {lref} range")
                    break
                hit = pids.get(h["patch_id"], "")
            if hit:
                res.blocked.append((h, lref, hit, rref))
                carriers.append(hit)
                hit_any.add(sha)
        if carriers:
            tip = _safe_tip(root, lsha, rsha, carriers, git)
            if tip:
                res.suggestions.append(f"git push origin {_short(tip)}:{rref}")
    for sha, h in live.items():
        if sha not in hit_any and git(root, "cat-file", "-e", f"{sha}^{{commit}}")[0] != 0:
            res.stale.append((h, "this commit isn't in the repo and no equivalent change is in this push — the hold is most likely stale; confirm, then clear"))
    return res


def render_gate(res: GateResult) -> str:
    lines = []
    for h, lref, hit, rref in res.blocked:
        how = "the commit itself" if hit == h["sha"] else f"the same change after a rebase, {_short(hit)}"
        lines.append(f"⛔ push-hold: this push {lref} -> {rref} would carry the held commit {_short(h['sha'])} \"{h.get('subject', '')}\" ({how})\n"
                     f"   held by: {h.get('by')} @ {h.get('ts')}; reason: {h.get('reason')}")
    if res.blocked:
        lines.append("   Right path: (1) ready to push -> bin/gideon-dev push-hold clear <sha> --reason '<why it can be pushed now>' (records your name)")
        lines += [f"        (2) push only the part before the hold: {s}" for s in res.suggestions] or \
                 ["        (2) your changes come after the hold; there is no prefix without it — ask whoever set the hold"]
        lines.append("   There is no skip switch, and never --no-verify.")
    for u in res.undecidable:
        lines.append(f"⛔ push-hold undecidable -> blocked (undecidable != exempt): {u}")
    for h, why in res.stale:
        lines.append(f"⚠ push-hold {_short(h['sha'])}:{why}")
    return "\n".join(lines)


# ================================================================ pre-push entry

RC_ENV_GATE = 4            # env registry gate (envreg.py): new env key unregistered / diff base not computable
#: The three ratchets in gatecheck.py (exemptions/rulestrength/fixtures) and enforcedrun.py's fourth leg each compute
#: their own rc (5/6/7/8); prepush() passes it to git unchanged instead of re-assigning another set here.
JUNIT_REL = Path(".rules-gate") / "prepush-junit.xml"

#: Full run in parallel per machine: machine -> cores left for others.
#: friday, 18 cores: 6 left for omlx-server (local models) and dev-harness autodev; mac, 10 cores: 2 for the foreground;
#: at most PARALLEL_MAX workers; unregistered machines (server, 4 cores) run serially.
PARALLEL_RESERVE = {"friday": 6, "mac": 2}
PARALLEL_MAX = 12


def parallel_args(host: str | None = None, cpus: int | None = None, have_xdist: bool | None = None) -> list[str]:
    """Whether to parallelize the full pre-push run -> pytest args (`-n N` or empty). No pytest-xdist / unknown machine / fewer than 2 workers -> serial."""
    from .. import hostid
    try:
        me = host or hostid.host_id()
    except hostid.HostUnknown:
        return []
    if me not in PARALLEL_RESERVE:
        return []
    if have_xdist is None:
        import importlib.util
        have_xdist = importlib.util.find_spec("xdist") is not None
    n = min(PARALLEL_MAX, (cpus if cpus is not None else (os.cpu_count() or 1)) - PARALLEL_RESERVE[me])
    return ["-n", str(n)] if have_xdist and n >= 2 else []


def working_tree_dirty(root: Path, git: GitFn = default_git) -> bool:
    """`git status --porcelain` non-empty = dirty. Undecidable (git error) counts as dirty — fail closed;
    never quietly treat "undecidable" as "clean" and skip the attribution diagnosis."""
    rc, out = git(root, "status", "--porcelain")
    return True if rc != 0 else bool(out.strip())


def _clean_worktree_rerun(root: Path, sha: str, pytest_args: list[str] | None, base_env: dict,
                         run: Callable[..., int] | None, git: GitFn) -> tuple[int | None, str]:
    """Create a throwaway `git worktree add --detach` of `sha` (the HEAD about to be pushed) and run the same pytest as a diagnosis.

    Created in a **sibling dir** of the repo (creating it under `/tmp` was measured to make tests that derive paths from
    the repo's parent fail extra there, adding unrelated false positives). Read-only diagnosis; `git worktree remove` afterwards regardless of outcome.
    Can't create / can't run -> `(None, <reason>)`; callers fail open (a failed diagnosis never changes the real red).
    """
    parent = Path(root).resolve().parent
    tmp = Path(tempfile.mkdtemp(prefix=".gideon-prepush-clean-", dir=parent))
    try:
        rc, out = git(root, "worktree", "add", "--detach", "-q", str(tmp), sha)
        if rc != 0:
            return None, f"could not create a clean copy: {(out or '')[:300]}"
        args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *(pytest_args or [])]
        e = dict(base_env or os.environ)
        e["PYTHONPATH"] = str(tmp / "src")
        crc = (run(args, cwd=str(tmp), env=e) if run is not None
              else subprocess.run(args, cwd=str(tmp), env=e, stdin=subprocess.DEVNULL).returncode)
        return crc, f"{tmp} (clean copy of HEAD {sha[:12]})"
    finally:
        git(root, "worktree", "remove", "--force", str(tmp))
        shutil.rmtree(tmp, ignore_errors=True)


def _report_red_tree(root: Path, rc: int, pytest_args: list[str] | None, base_env: dict,
                     run: Callable[..., int] | None, git: GitFn, log) -> None:
    """Full suite red (rc != 0): first say which tree it ran on; dirty worktree -> rerun in a clean copy of HEAD as a diagnosis.

    Diagnosis only; never changes this push's verdict (the caller already holds and returns the real `rc`) —
    any error in the diagnosis fails open (the "diagnosis" must never swallow or mask the real red).
    """
    try:
        _, branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
        _, sha = git(root, "rev-parse", "HEAD")
        sha = sha.strip()
        dirty = working_tree_dirty(root, git)
        print(f"🌳 pre-push red (rc={rc}) ran on: {root} (branch {branch.strip()}, HEAD {sha[:12]}, "
             f"{'worktree has uncommitted changes' if dirty else 'worktree clean — these commits themselves are red'})", file=log, flush=True)
        if not dirty:
            return
        print("⚠ the worktree is dirty: rerunning in a clean copy of HEAD to rule out uncommitted changes "
             "(diagnosis only; does NOT change whether this push passes)…", file=log, flush=True)
        crc, desc = _clean_worktree_rerun(root, sha, pytest_args, base_env, run, git)
        if crc == 0:
            print(f"   ✅ {desc} full suite green — this red comes from **uncommitted changes** in the worktree, not in the commits being pushed; "
                 "clean up the worktree (commit what should be committed, drop the rest) and rerun.", file=log, flush=True)
        elif crc is None:
            print(f"   ⚠ diagnosis didn't run (verdict unaffected, still rc={rc}): {desc}", file=log, flush=True)
        else:
            print(f"   ❌ {desc} still red on rerun — not the dirty tree's fault; the commits themselves are broken.", file=log, flush=True)
    except Exception as exc:                                    # noqa: BLE001 the diagnosis leg must never mask / rewrite the real red
        print(f"⚠ the red-run attribution diagnosis itself failed (verdict unaffected, still rc={rc}): {exc}", file=log, flush=True)


def prepush(root: Path, ref_text: str, *, pytest_args: list[str] | None = None, env: dict | None = None,
            log=None, run: Callable[..., int] | None = None, git: GitFn = default_git) -> int:
    """githooks/pre-push: (1) env registry gate -> (1.5) gate self-check trio (ratchets) -> (2) hold gate (cheap, first) ->
    (3) per-machine serial lock -> (4) full suite -> (4.5) enforced_by must-run check. Returns the exit code git sees."""
    log = log or sys.stderr
    from . import envreg as ER
    from . import enforcedrun as EF
    from . import gatecheck as GC
    env_vars = env if env is not None else os.environ
    allow = [k for k in str(env_vars.get(ER.ESCAPE_ENV, "")).split(",") if k.strip()]
    would_rc, _ = ER.check(root, git=git) if allow else (0, "")   # record only when the escape hatch actually matters; don't log noise for unused settings
    erc, emsg = ER.check(root, allow=allow, git=git)
    if emsg:
        print(emsg, file=log, flush=True)
    if allow and would_rc == 3:
        ER.record_allow(root, allow)
    if erc:
        return RC_ENV_GATE
    grc, gmsg = GC.check(root, git=git)
    if gmsg:
        print(gmsg, file=log, flush=True)
    if grc:
        return grc
    res = gate(root, ref_text, git)
    if msg := render_gate(res):
        print(msg, file=log, flush=True)
    if res.rc:
        return res.rc
    limit = wait_budget(env)
    if pytest_args is None:
        pytest_args = parallel_args()          # friday parallelizes by core count, other machines run serially
    _, branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    with prepush_lock(wait_s=limit, cwd=str(root), branch=branch.strip(), log=log) as (got, waited, desc):
        if not got:
            print(render_busy(waited, limit, desc), file=log, flush=True)
            return RC_LOCK_BUSY
        if waited >= 1:
            print(f"🔓 pre-push: got the lock after queueing {waited:.0f}s, starting the full suite", file=log, flush=True)
        junit = Path(root) / JUNIT_REL
        junit.parent.mkdir(parents=True, exist_ok=True)
        args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                f"--junitxml={junit}", *(pytest_args or [])]
        e = dict(os.environ)
        e["PYTHONPATH"] = str(Path(root) / "src")
        rc = (run(args, cwd=str(root), env=e) if run is not None
              else subprocess.run(args, cwd=str(root), env=e, stdin=subprocess.DEVNULL).returncode)
        if rc != 0:
            _report_red_tree(root, rc, pytest_args, e, run, git, log)
            return rc
        frc, fmsg = EF.check(root, junit)
        if fmsg:
            print(fmsg, file=log, flush=True)
        return frc or rc
