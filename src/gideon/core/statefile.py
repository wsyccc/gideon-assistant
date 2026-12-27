# -*- coding: utf-8 -*-
"""Read-modify-write of JSON state files (since the message queue runs topics in parallel, ⛔ a stale snapshot writing back over others' changes).

A dict / list returned by `load` remembers how it was read; `save` does a three-way merge: writes only **your own changes** onto what's on disk
(what other topics / card callbacks added or deleted meanwhile is kept). A plain dict / list (built by yourself) = full overwrite, as before.
One in-process lock + flock per file (a directory shared by two bot processes); unique temp file names (⛔ two threads writing one .tmp).
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_GUARD = threading.Lock()
_LOCKS: dict[str, threading.RLock] = {}
_MISSING = object()


class TrackedDict(dict):
    base: Any = None
    path: str = ""


class TrackedList(list):
    base: Any = None
    path: str = ""


def _read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _MISSING


def _plain(value: Any) -> Any:
    """Deep copy without the markers (copying a dict / list subclass would carry base along, nesting deeper each time)."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return copy.deepcopy(value)


def load(path: Path, default: Any) -> Any:
    got = _read(path)
    value = _plain(default) if got is _MISSING else got
    if not isinstance(value, (dict, list)):
        return value
    out = TrackedDict(value) if isinstance(value, dict) else TrackedList(value)
    out.base, out.path = _plain(value), str(path)
    return out


def merge(base: Any, ours: Any, theirs: Any) -> Any:
    """Three-way merge: if only one side changed, take it; if both did, dicts recurse by key, lists merge adds/removes, otherwise ours wins."""
    if _same(ours, base):
        return theirs
    if _same(theirs, base) or _same(ours, theirs):
        return ours
    if isinstance(ours, dict) and isinstance(theirs, dict) and not (_record(ours) or _record(theirs)):
        old = base if isinstance(base, dict) else {}
        out = {}
        for k in (*theirs, *(k for k in ours if k not in theirs)):
            v = merge(old.get(k, _MISSING), ours.get(k, _MISSING), theirs.get(k, _MISSING))
            if v is not _MISSING:
                out[k] = v
        return out
    if isinstance(ours, list) and isinstance(theirs, list):
        old = base if isinstance(base, list) else []
        removed = [x for x in old if x not in ours]
        kept = [x for x in theirs if x not in removed]
        return kept + [x for x in ours if x not in old and x not in kept]
    return ours


def _record(value: dict) -> bool:
    """A single record (confirm card, todo): replaced whole, ⛔ splicing two versions' fields (card shows one, click runs two)."""
    return "ts" in value or "pid" in value


def _same(a: Any, b: Any) -> bool:
    if a is _MISSING or b is _MISSING:
        return a is b
    try:                                  # compare as serialized: True vs 1 at any depth counts as a change
        return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    except (TypeError, ValueError):       # mixed key types can't be sorted
        return a == b


@contextmanager
def locked(path: Path):
    """Mutual exclusion in-process + across processes (same file)."""
    key = str(path)
    with _GUARD:
        lk = _LOCKS.setdefault(key, threading.RLock())
    with lk, open(f"{key}.lck", "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def write(path: Path, data: Any) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path: Path, data: Any) -> None:
    with locked(path):
        if isinstance(data, (TrackedDict, TrackedList)) and data.path == str(path):
            theirs = _read(path)
            ours = _plain(data)
            write(path, ours if theirs is _MISSING else merge(data.base, ours, theirs))
            data.base = ours
        else:
            write(path, data)
