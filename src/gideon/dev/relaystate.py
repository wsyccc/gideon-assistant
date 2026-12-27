"""Relay state and completion I/O, usable while the relay engine cannot import."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

DONE, BLOCKED = "done", "blocked"
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def state_root() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "relay"


def session_dir(session_id: str) -> Path:
    if not SESSION_ID.fullmatch(session_id):
        raise ValueError("relay session id must be a single directory name")
    return state_root() / session_id


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def log_event(sdir: Path, kind: str, **fields) -> None:
    sdir.mkdir(parents=True, exist_ok=True)
    rec = {"at": now_utc().isoformat(timespec="seconds"), "event": kind, **fields}
    with (sdir / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{local}] {kind} {json.dumps(fields, ensure_ascii=False, default=str)}", flush=True)


def marker(sdir: Path) -> tuple[str, str] | None:
    for name in (DONE, BLOCKED):
        p = sdir / name
        if p.exists():
            try:
                return name, p.read_text(encoding="utf-8").strip()
            except OSError:
                return name, ""
    return None


def write_marker(session_id: str, kind: str, note: str = "") -> Path:
    sdir = session_dir(session_id)
    sdir.mkdir(parents=True, exist_ok=True)
    p = sdir / kind
    p.write_text(f"{now_utc().isoformat(timespec='seconds')} {note}".strip() + "\n", encoding="utf-8")
    log_event(sdir, f"marker_{kind}", note=note)
    return p
