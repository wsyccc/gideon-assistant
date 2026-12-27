#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cron entry of codex-binary-guard: server cron runs one round every 15 minutes; the logic is in gideon.agents.codexbin.
⛔ Do not write it as `bin/gideon-python -m gideon.agents.codexbin`: bin/gideon-python has no src on its path, so cron hits ModuleNotFoundError."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.agents.codexbin import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
