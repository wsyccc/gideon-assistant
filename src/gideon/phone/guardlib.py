# -*- coding: utf-8 -*-
"""Load the code gate `autocheckin.phoneguard` from the check-in framework (it lives there so the stdlib-only check-in scripts can import it)."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

CHECKIN_PKG_DIR = Path(__file__).resolve().parents[3] / "services/android_checkin/auto_checkin"
if str(CHECKIN_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(CHECKIN_PKG_DIR))

phoneguard = importlib.import_module("autocheckin.phoneguard")
adbdoor = importlib.import_module("autocheckin.adbdoor")

__all__ = ["phoneguard", "adbdoor", "CHECKIN_PKG_DIR"]
