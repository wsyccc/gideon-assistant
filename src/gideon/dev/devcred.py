# -*- coding: utf-8 -*-
"""One-time dev-session credentials: let hooks recognize dispatch sessions started by a CLI without `--agent` (Codex)
as dev sessions.

Claude dev sessions are identified by `agent_type` in the hook input (set by the CLI, not changeable by the session);
Codex hook input has no such field. Dispatch issues one credential per codex session, **env var + file, both required**:

- env `CRED_ENV` = random token: only in the codex process environment; hooks are its children and inherit it. A shell
  inside the session cannot change the parent's environment (`codexdev` also strips it from the shell tool's env).
- file `<state dir>/devcreds/<sha256(token)>.json` (dir 0700, file 0600, owned by the user): backlog item, expert,
  worktree, engine, expiry. The token itself is not stored. Dispatch renews it before each round (`refresh`) and
  deletes it when the session ends (`revoke`).

`identity()` accepts a credential only if: token shape is valid, file exists with correct permissions, not expired,
worktree = this repo root (`C.REPO_ROOT`) and is a linked worktree (`.git` is a file; the main clone never counts).
Any failure -> None = not a dev session (gated like the main session).
Threat model: stops casual edits (interactive Codex / main session lack the variable); does not stop the same user
from launching a new process with the token, which is equivalent to running `claude --agent gideon-dev` directly.
See docs/design/codex-dev.md, "Identity".
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

CRED_ENV = "GIDEON_DEV_CRED"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
#: Leftover credential files this long past expiry are cleaned up on the next issue (revoke never ran after kill -9)
STALE_S = 24 * 3600


@dataclass(frozen=True)
class Cred:
    item: str
    expert: str
    worktree: str
    engine: str
    session: str
    expires_at: float


def cred_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "devcreds"


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _path(token: str) -> Path:
    return cred_dir() / f"{digest(token)}.json"


def _write(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def issue(*, item: str, expert: str, worktree: Path | str, engine: str, session: str, ttl_s: float,
          now: float | None = None) -> str:
    """Issue a credential -> token (caller puts it in the child env as `CRED_ENV`; ⛔ never in logs / argv)."""
    t = time.time() if now is None else now
    sweep(t)
    token = secrets.token_urlsafe(32)
    _write(_path(token), {"item": item, "expert": expert, "worktree": str(Path(worktree).resolve()),
                          "engine": engine, "session": session, "issued_at": t, "expires_at": t + ttl_s})
    return token


def refresh(token: str, ttl_s: float, now: float | None = None) -> bool:
    """Renew (before each round); missing / broken credential -> False (caller continues; hooks then gate it as the
    main session, so nothing is wrongly allowed)."""
    rec = _load(token)
    if rec is None:
        return False
    rec["expires_at"] = (time.time() if now is None else now) + ttl_s
    _write(_path(token), rec)
    return True


def revoke(token: str) -> None:
    if _TOKEN_RE.match(token or ""):
        _path(token).unlink(missing_ok=True)


def sweep(now: float | None = None) -> int:
    """Delete leftover credentials expired for more than STALE_S."""
    t = time.time() if now is None else now
    n = 0
    d = cred_dir()
    for f in d.glob("*.json") if d.is_dir() else []:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            dead = float(rec.get("expires_at", 0)) + STALE_S < t
        except (OSError, ValueError, TypeError, AttributeError):
            dead = True
        if dead:
            f.unlink(missing_ok=True)
            n += 1
    return n


def _load(token: str) -> dict | None:
    if not _TOKEN_RE.match(token or ""):
        return None
    f = _path(token)
    try:
        st = f.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return None                                   # symlinks / other owners / loosened permissions: rejected
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def is_linked_worktree(root: Path) -> bool:
    """`.git` is a file = created by `git worktree add` (a dispatch worktree); the main clone's `.git` is a directory."""
    return (Path(root) / ".git").is_file()


def identity(env: Mapping[str, str] | None = None, root: Path | None = None, now: float | None = None) -> Cred | None:
    """Credential in this process's environment -> Cred; absent / invalid -> None. `root` defaults to this repo root."""
    env = os.environ if env is None else env
    token = str(env.get(CRED_ENV) or "")
    rec = _load(token)
    if rec is None:
        return None
    try:
        exp = float(rec.get("expires_at", 0))
    except (TypeError, ValueError):
        return None
    wt, expert = str(rec.get("worktree") or ""), str(rec.get("expert") or "")
    if exp <= (time.time() if now is None else now) or not expert or not wt:
        return None
    if root is None:
        from .. import config as C
        root = C.REPO_ROOT
    try:
        same = Path(wt).resolve() == Path(root).resolve()
    except OSError:
        return None
    if not same or not is_linked_worktree(Path(root)):
        return None
    return Cred(item=str(rec.get("item") or ""), expert=expert, worktree=wt, engine=str(rec.get("engine") or ""),
                session=str(rec.get("session") or ""), expires_at=exp)
