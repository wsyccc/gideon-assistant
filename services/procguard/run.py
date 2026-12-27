# -*- coding: utf-8 -*-
"""Scheduled entry of procguard: `bin/gideon-python services/procguard/run.py tick|fleet|status|digest`.
When cron / launchd run `bin/gideon-python <script.py>` directly, src is not on the path; add it here, then call `gideon.dev.procguard.main` (as disk_guard does)."""
from __future__ import annotations

import sys
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[2] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from gideon.dev import procguard

if __name__ == "__main__":
    sys.exit(procguard.main())
