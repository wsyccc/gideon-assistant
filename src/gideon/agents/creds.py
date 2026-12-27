# -*- coding: utf-8 -*-
"""Credential redaction and fingerprints (only these two pure functions remain).

Account credentials (Claude token / Codex auth.json) live **only in the account pool**: the pool on friday holds the source of truth, fleet-push delivers
credential files to each machine, and Gideon gets "account → env / config dir" through the pool interface (`poolclient` / `poolflow` / `poolcodex`);
it never connects to the NAS DB to read credential tables and never generates / caches credential files (the old `Creds` class and local copies are gone).
This module only provides:

- `scrub`: replace JWTs / `rt.` refresh tokens / `sk-ant-`-shaped strings with a placeholder (before error text, model output or logs leave);
- `fingerprint`: first 16 hex chars of sha256; only this appears in state and logs.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*")
_RT_RE = re.compile(r"\brt\.[A-Za-z0-9_\-.]{16,}")
_ANT_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}")
#: OpenAI-style API key (`CODEX_API_KEY` of the paid codex slot): `sk-` / `sk-proj-` / `sk-svcacct-` followed by 24+ chars
_OPENAI_KEY_RE = re.compile(r"(?<![A-Za-z0-9_\-])sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{24,}")


def fingerprint(value: str) -> str:
    """First 16 hex chars of sha256; empty → ""."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16] if value else ""


def scrub(text: str) -> str:
    out = _JWT_RE.sub("<打码>", str(text or ""))  # shared redaction marker (asserted across modules)
    out = _RT_RE.sub("<打码>", out)
    out = _ANT_RE.sub("<打码>", out)
    return _OPENAI_KEY_RE.sub("<打码>", out)


#: credential copies older Gideon cached itself (projection of the tokens / auth.json in the NAS DB): credentials live only in the pool, these files should not exist
LEGACY_COPIES = ("credentials.json",)


def purge_legacy_copies(root: Path | None = None) -> list[str]:
    """Delete credential copies older versions left in `<state dir>/agents/` (idempotent; undeletable = skipped); returns deleted file names."""
    from .base import agents_dir
    base = Path(root) if root is not None else agents_dir()
    gone = []
    for name in LEGACY_COPIES:
        f = base / name
        try:
            f.unlink()
            gone.append(name)
        except FileNotFoundError:
            continue
        except OSError:
            continue
    return gone
