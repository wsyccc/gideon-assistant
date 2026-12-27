# -*- coding: utf-8 -*-
"""Local spool: received messages are written here first (⛔ the receiving thread never touches the DB); the scheduler thread inserts them into the NAS PG in order, deleting only after success; kept while the DB is down.

Two record kinds: {"op": "enqueue", "env": …} (received message), {"op": "done", "sources": […]} (processed but not recorded).
`keep/` holds originals of messages with credentials that never enter the DB (deleted after processing). Directories 0700, files 0600, file and directory fsync'd after writing."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path


def _sync_dir(path: Path) -> None:
    d = os.open(path, os.O_RDONLY)
    try:
        os.fsync(d)
    finally:
        os.close(d)


def _write(path: Path, data: dict) -> None:
    new = [p for p in (path.parent, *path.parent.parents) if not p.exists()]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for p in new:
        _sync_dir(p.parent)          # each newly created directory level: its entry in the parent must be durable too
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    _sync_dir(path.parent)           # the rename itself must be durable too


class Spool:
    def __init__(self, root: Path):
        self.dir = Path(root)
        self._lock = threading.Lock()
        self._last = 0
        self.blocked = False          # the last items() had records that couldn't be read (temporary error)

    def _next(self) -> int:
        """Monotonically increasing file sequence (⛔ a system clock rollback must not slot in before older records)."""
        with self._lock:
            if not self._last and self.dir.is_dir():
                got = (p.name.partition("-")[0] for p in self.dir.glob("*-*.json"))
                self._last = max((int(x) for x in got if x.isdigit()), default=0)
            self._last = max(time.time_ns(), self._last + 1)
            return self._last

    def put(self, record: dict) -> Path:
        p = self.dir / f"{self._next():020d}-{uuid.uuid4().hex[:8]}.json"
        _write(p, record)
        return p

    def items(self) -> list[tuple[Path, dict]]:
        """In order. Bad content is renamed .bad for a human, ⛔ not blocking later ones; temporarily unreadable (disk / handles) stops there to retry, keeping order."""
        out, self.blocked = [], False
        for p in sorted(self.dir.glob("*.json")) if self.dir.is_dir() else []:
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(rec, dict) or "op" not in rec:
                    raise ValueError("missing op")
            except FileNotFoundError:
                continue
            except OSError as e:
                print(f"msgq: spool file temporarily unreadable {p.name} {type(e).__name__}")
                self.blocked = True
                break
            except ValueError as e:
                print(f"msgq: spool file broken {p.name} {type(e).__name__}, renamed .bad")
                p.replace(p.with_suffix(".bad"))
                continue
            out.append((p, rec))
        return out

    def pending(self) -> bool:
        return self.dir.is_dir() and any(self.dir.glob("*.json"))

    # ---- originals that never enter the DB ----

    def _kept(self, source_msg_id: str) -> Path:
        return self.dir / "keep" / f"{hashlib.sha256(source_msg_id.encode()).hexdigest()}.json"

    def keep(self, source_msg_id: str, doc: dict) -> None:
        _write(self._kept(source_msg_id), doc)

    def recall(self, source_msg_id: str) -> dict | None:
        try:
            return json.loads(self._kept(source_msg_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def drop(self, source_msg_id: str) -> None:
        self._kept(source_msg_id).unlink(missing_ok=True)
