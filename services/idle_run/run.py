#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""idle-run scheduled entry point: cron calls it every 15 minutes to process newly registered idle items. Can also be run by hand: run.py <subcommand…> (same as gideon.idle.cli)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.idle.cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] or ["run"]))
