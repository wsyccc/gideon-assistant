#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tesla-charge-remind cron entry point: runs every 2 minutes on the server; logic lives in gideon.tesla_charge."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.tesla_charge import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
