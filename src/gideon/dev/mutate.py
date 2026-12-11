# -*- coding: utf-8 -*-
"""Mutation probe: prove a test "has teeth" — deliberately break the code; the test must go red.

    bin/gideon-dev mutate --file src/gideon/core/executor.py --find 'if not fresh:' --replace 'if False:' \
                          --test tests/test_core.py::test_same_request_id_never_reruns_side_effect

Copies the repo (git-tracked files only) into a temp dir, applies the one edit, runs the given test:
- test red -> has teeth (exit 0); test still green -> no teeth (exit 1, rewrite the test); find missing / not unique -> exit 2.
Never touches the worktree itself.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .. import config as C


def probe(file: str, find: str, replace: str, test: str, root: Path | None = None) -> tuple[int, str]:
    root = root or C.REPO_ROOT
    src = (root / file).read_text(encoding="utf-8")
    n = src.count(find)
    if n != 1:
        return 2, f"--find occurs {n} times in {file}; it must occur exactly once"
    files = subprocess.run(["git", "-C", str(root), "ls-files", "-co", "--exclude-standard"], capture_output=True,
                           text=True, check=True).stdout.splitlines()
    with tempfile.TemporaryDirectory(prefix="gideon-mutate-") as td:
        tmp = Path(td)
        for f in files:
            s = root / f
            if s.is_file():
                (tmp / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(s, tmp / f)
        (tmp / file).write_text(src.replace(find, replace), encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(tmp / "src"))
        p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", test],
                           cwd=tmp, env=env, capture_output=True, text=True, timeout=600)
    tail = "\n".join(p.stdout.strip().splitlines()[-3:])
    if p.returncode == 0:
        return 1, f"NO TEETH: code was broken and {test} stayed green — this test cannot catch this regression\n{tail}"
    return 0, f"HAS TEETH: {test} went red after the break\n{tail}"
