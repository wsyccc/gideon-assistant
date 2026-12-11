# -*- coding: utf-8 -*-
"""Implementation of `gideon-dev sessions ...`."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import archive as A



def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "sessions"


def cmd_sync(dry_run: bool) -> int:
    home = Path.home()
    rep = A.sync(home, A.Index(state_dir() / "index.json"), A.ssh_runner("nas"),
                 overrides=A.load_overrides(), dry_run=dry_run)
    print(json.dumps(rep.as_dict(), ensure_ascii=False, indent=1))
    return 1 if rep.failed else 0


def cmd_find(query: str, limit: int, body: bool = True) -> int:
    hits = A.find(Path.home(), A.Index(state_dir() / "index.json"), query, overrides=A.load_overrides(), limit=limit,
                  body=body)
    print(json.dumps(hits, ensure_ascii=False, indent=1))
    return 0 if hits else 1


def cmd_distill(limit: int, dry_run: bool) -> int:
    from . import distill as D
    rep = D.distill(Path.home(), state_dir(), overrides=A.load_overrides(), limit=limit, dry_run=dry_run)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 1 if rep["failed"] else 0


def cmd_candidates() -> int:
    from . import distill as D
    rows = D.load_candidates(state_dir() / "candidates.jsonl")
    print(json.dumps(rows, ensure_ascii=False, indent=1))
    return 0
