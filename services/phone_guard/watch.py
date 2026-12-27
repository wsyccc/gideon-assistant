# -*- coding: utf-8 -*-
"""Resident entry of the guard for the receive-only SIM (pm2 `phone-guard`, server). Logic in `gideon.phone.watch`."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

if __name__ == "__main__":
    sys.exit(importlib.import_module("gideon.phone.watch").main())
