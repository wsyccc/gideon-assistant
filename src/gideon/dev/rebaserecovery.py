"""Inspect and recover a dispatch worktree from a stopped rebase."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

CAUSE = "rebase_conflict"
BLOCK_NOTE = "rebase in progress; Python files still have conflict markers"
MARKER = re.compile(rb"(?m)^<{7,}(?: |$)")


def _git(root: Path, *args: str) -> bytes | None:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=15)
        return proc.stdout if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _state_dir(root: Path) -> Path | None:
    if not (root / ".git").is_file():
        return None
    gitdir = _git(root, "rev-parse", "--absolute-git-dir")
    if gitdir:
        parent = Path(os.fsdecode(gitdir.rstrip(b"\n")))
        return next((parent / name for name in ("rebase-merge", "rebase-apply") if (parent / name).is_dir()), None)
    return None


def branch(root: Path) -> str:
    state = _state_dir(root)
    try:
        return (state / "head-name").read_text().strip() if state else ""
    except (OSError, UnicodeError):
        return ""


@dataclass(frozen=True)
class Conflict:
    branch: str
    original: str
    onto: str
    progress: str


def inspect(root: Path) -> Conflict | None:
    state = _state_dir(root)
    if state is None:
        return None
    unmerged = _git(root, "diff", "--name-only", "--diff-filter=U", "-z")
    if not unmerged:
        return None
    try:
        files = (root / os.fsdecode(path) for path in unmerged.split(b"\0") if path.endswith(b".py"))
        if not any(p.is_file() and not p.is_symlink() and MARKER.search(p.read_bytes()) for p in files):
            return None
        head_name = state / "head-name"
        created = head_name.stat()
        branch, original, onto = ((state / name).read_text().strip() for name in ("head-name", "orig-head", "onto"))
    except (OSError, UnicodeError):
        return None
    diff = _git(root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD")
    head = _git(root, "rev-parse", "HEAD")
    if diff is None or not head:
        return None
    identity = f"{created.st_ino}:{created.st_ctime_ns}:{branch}:{original}:{onto}\n".encode()
    return Conflict(branch, original, onto, hashlib.sha256(identity + head + unmerged + diff).hexdigest())


def _paths(raw: bytes) -> set[PurePosixPath]:
    return {PurePosixPath(os.fsdecode(path)) for path in raw.split(b"\0") if path}


def _ignored_paths_clear(root: Path, original: str) -> bool:
    ignored = _git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    if ignored == b"":
        return True
    restored = _git(root, "ls-tree", "-r", "--name-only", "-z", original)
    if ignored is None or restored is None:
        return False
    before, after = _paths(ignored), _paths(restored)
    return not (before & after or any(before.intersection(p.parents) for p in after)
                or any(after.intersection(p.parents) for p in before))


def abort(root: Path, conflict: Conflict, expected_branch: str) -> bool:
    """Abort only the inspected rebase. Confirm the original commit and branch before redispatch."""
    if conflict.branch != f"refs/heads/{expected_branch}" or inspect(root) != conflict:
        return False
    original = (conflict.original + "\n").encode()
    if (_git(root, "rev-parse", conflict.branch) != original
            or _git(root, "rev-parse", "HEAD") != (conflict.onto + "\n").encode()):
        return False
    # AUTO_MERGE is the tree Git left when it stopped on the conflict. Abort only if worktree and staged changes still match it.
    if (_git(root, "diff", "--no-ext-diff", "--no-textconv", "--quiet", "AUTO_MERGE", "--") != b""
            or _git(root, "diff", "--cached", "--no-ext-diff", "--diff-filter=ACDMRT", "--quiet", "AUTO_MERGE", "--") != b""
            or _git(root, "ls-files", "--others", "--exclude-standard", "-z") != b""
            or not _ignored_paths_clear(root, conflict.original)):
        return False
    rc = _git(root, "rebase", "--abort")
    return (rc is not None and _state_dir(root) is None
            and _git(root, "symbolic-ref", "HEAD") == (conflict.branch + "\n").encode()
            and _git(root, "rev-parse", "HEAD") == original
            and _git(root, "diff", "--name-only", "--diff-filter=U", "-z") == b"")
