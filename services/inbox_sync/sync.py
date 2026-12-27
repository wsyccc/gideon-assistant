# -*- coding: utf-8 -*-
"""Sync entry for the secretary's unified message table (server cron inbox-sync runs `sync --real`). All rules live in src/gideon/inbox/sync.py;
this file only puts the repo root / src on the path (under cron `python -m gideon…` cannot find the package). Manual: docs/design/inbox.md."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from gideon.inbox.sync import main

if __name__ == "__main__":
    sys.exit(main())
