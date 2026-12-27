#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Program entry for the three Raycast "open a Claude session" entries (runs on the MacBook; logic in gideon.ccopen)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.ccopen.cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
