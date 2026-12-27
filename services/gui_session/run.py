#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gui-session scheduled entry: server cron checks friday / rusty every 12 minutes; the logic is in gideon.hostguard.guisession_flow."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from gideon.hostguard.guisession_flow import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
