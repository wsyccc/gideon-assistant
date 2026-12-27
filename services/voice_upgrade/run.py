# -*- coding: utf-8 -*-
"""launchd (friday) hourly tick: `gideon-voice upgrade --scheduled` (really runs once a day; docs/design/voice-upgrade.md)."""
from __future__ import annotations

import sys
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[2] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)


if __name__ == "__main__":
    from gideon.voice.__main__ import main
    sys.exit(main(["upgrade", "--scheduled"]))
