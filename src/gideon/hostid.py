# -*- coding: utf-8 -*-
""""Which machine am I on" -- the single source. ⛔ Unrecognized means an error, never a default (Friday mistaken for the MacBook would run the wrong things).

Precedence: env GIDEON_HOST_ID -> ~/.config/gideon/host.toml (written by `bin/bootstrap --host <id>`) -> known host names.
"""
from __future__ import annotations

import os
import socket
import tomllib
from pathlib import Path

HOST_FILE = Path(os.path.expanduser("~/.config/gideon/host.toml"))
#: Known host names (lowercase prefixes) -> machine id. Only a fallback; new machines are always registered explicitly via bootstrap.
KNOWN_HOSTNAMES = {"alexs-macbook": "mac", "rustys-mac-mini": "rusty", "server": "server"}
#: Machines where code is changed (`docs/dev/placement.md`: code changes only on the MacBook (later Friday); other clones only git pull --ff-only).
#: The non-dev-machine write gate (machinegate.py) uses this (unknown machine identity = not a dev machine, fail-closed).
DEV_HOSTS = frozenset({"mac", "friday"})


class HostUnknown(RuntimeError):
    pass


def host_id(host_file: Path | None = None) -> str:
    v = os.environ.get("GIDEON_HOST_ID", "").strip()
    if v:
        return v
    p = host_file or HOST_FILE
    if p.exists():
        d = tomllib.loads(p.read_text(encoding="utf-8"))
        if d.get("id"):
            return str(d["id"])
    h = socket.gethostname().lower()
    for prefix, mid in KNOWN_HOSTNAMES.items():
        if h == prefix or h.startswith(prefix):
            return mid
    raise HostUnknown(f"unrecognized machine ({socket.gethostname()}): run bin/bootstrap --host <machine id>")


def machine_name() -> str:
    """This machine's name in the fleet (host_id -> hostname); falls back to `socket.gethostname()` when the identity is unknown (pool tickets / watchdog only use it as a label). Never raises."""
    try:
        return host_id()
    except (OSError, ValueError, RuntimeError, LookupError):
        return socket.gethostname() or "unknown"


def is_dev_host(host_file: Path | None = None) -> bool:
    """May code be changed directly on this machine? Unknown identity (HostUnknown) -> False: an unidentified machine is never a dev machine (fail-closed)."""
    try:
        return host_id(host_file) in DEV_HOSTS
    except HostUnknown:
        return False
