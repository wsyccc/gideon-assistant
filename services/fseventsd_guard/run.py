#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fseventsd-guard scheduled-job entry: friday launchd, one tick every 120 s; logic in gideon.hostguard.fsevents_flow."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.hostguard.fsevents_flow import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
