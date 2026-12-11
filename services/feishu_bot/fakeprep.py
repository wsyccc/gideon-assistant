"""Test double: fake executor preflight (reuses the real executor's prepare, pinned to 2026-11-05) plus normalized write-argument samples."""
from __future__ import annotations

from datetime import datetime, timezone

NORM = {"date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}


class PrepMixin:
    def prepare(self, cid, args):
        from gideon.core.executor import Executor
        return Executor.prepare(self, cid, args)

    def now(self):
        return datetime(2026, 11, 5, 12, tzinfo=timezone.utc)
