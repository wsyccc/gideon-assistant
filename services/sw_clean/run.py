#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""swclean scheduled-job entry: friday launchd cleans the four machines once a day; logic in gideon.hostguard.swclean."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.hostguard.swclean import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
