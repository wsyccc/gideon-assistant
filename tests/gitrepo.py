# -*- coding: utf-8 -*-
"""Temp git repo helpers for tests: `test_exemptions.py` / `test_rulestrength.py` / `test_fixtures.py` /
`test_enforcedrun.py` all need the minimal "origin (bare) + work (clone)" scaffold to compute merge-base / HEAD diffs,
so it lives here once instead of in four files."""
from __future__ import annotations

import subprocess
from pathlib import Path

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
          "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def git(r: Path, *a: str) -> str:
    return subprocess.run(["git", *a], cwd=r, check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    """`origin.git` (bare) + `work` (clone, no commits yet); the caller writes files, commits and pushes in `work`."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    return work


def commit_all(work: Path, msg: str) -> str:
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", msg)
    return git(work, "rev-parse", "HEAD")


def push(work: Path) -> None:
    git(work, "push", "-q", "origin", "HEAD:main")


def base_commit(tmp_path: Path, *, msg: str = "init") -> Path:
    """The common case: create the repos, add a placeholder `README` commit, push to `origin/main`, return `work`
    (later changes are the "to be pushed" part; `resolve_base()` lands on this commit)."""
    work = make_repo(tmp_path)
    (work / "README.md").write_text("placeholder\n")
    commit_all(work, msg)
    push(work)
    return work
