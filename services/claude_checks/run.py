#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Install / check entry of the global Claude checks on the four machines (hourly launchd patrol on friday; logic in gideon.hostguard.claudechecks)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.hostguard.claudechecks import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
