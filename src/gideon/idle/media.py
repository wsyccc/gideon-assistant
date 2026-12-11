# -*- coding: utf-8 -*-
"""NAS idle-items folder: `/volume1/家/闲置/<item>/` holds photos / videos. Lists folders read-only over the fixed `ssh nas` and pulls the first few images into a local temp dir for recognition.
Paths go through shlex.quote only and must stay inside the root (.. rejected). run is injectable (tests)."""
from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

NAS = "nas"
# Default `/volume1/家/闲置` (a DSM shared folder "家" (home) / subfolder "闲置" (idle), readable by the ssh account); GIDEON_IDLE_ROOT overrides it (tests / relocation)
ROOT_DIR = os.environ.get("GIDEON_IDLE_ROOT", "/volume1/家/闲置").rstrip("/")
IMG = (".jpg", ".jpeg", ".png", ".webp", ".heic")
VID = (".mp4", ".mov", ".m4v")
MAX_IMG_BYTES = 8_000_000
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


class MediaError(Exception):
    pass


def _run(argv: list[str], timeout: float = 30) -> tuple[int, bytes]:
    p = subprocess.run(argv, capture_output=True, timeout=timeout)
    return p.returncode, p.stdout


def folder_of(name: str) -> str:
    n = name.strip().rstrip("/")
    if not n or ".." in n.split("/") or n.startswith("/"):
        raise MediaError(f"invalid item folder name: {name!r}")
    return f"{ROOT_DIR}/{n}"


def list_items(run=_run) -> list[str]:
    rc, out = run([*SSH, NAS, f"ls -1 -- {shlex.quote(ROOT_DIR)}"])
    if rc != 0:
        raise MediaError(f"cannot list {ROOT_DIR} (rc={rc})")
    return [x for x in out.decode("utf-8", "replace").splitlines() if x.strip()]


def list_media(folder: str, run=_run) -> dict:
    if not folder.startswith(ROOT_DIR + "/") or ".." in folder:
        raise MediaError(f"folder is not inside {ROOT_DIR}: {folder}")
    rc, out = run([*SSH, NAS, f"ls -1 -- {shlex.quote(folder)}"])
    if rc != 0:
        raise MediaError(f"cannot list {folder} (rc={rc})")
    names = [x for x in out.decode("utf-8", "replace").splitlines() if x.strip()]
    return {"images": [n for n in names if n.lower().endswith(IMG)], "videos": [n for n in names if n.lower().endswith(VID)]}


def fetch_images(folder: str, names: list[str], dest: Path, limit: int = 4, run=_run) -> list[str]:
    """Pull the first `limit` images into dest (local temp dir) and return local paths; files over 8MB / failed pulls are skipped."""
    got: list[str] = []
    for n in names:
        if len(got) >= limit:
            break
        if "/" in n or n.startswith("."):
            continue
        rc, data = run([*SSH, NAS, f"cat -- {shlex.quote(folder + '/' + n)}"], 60)
        if rc != 0 or not data or len(data) > MAX_IMG_BYTES:
            continue
        p = dest / n
        p.write_bytes(data)
        got.append(str(p))
    return got
