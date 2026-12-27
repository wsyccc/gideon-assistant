#!/usr/bin/env python3
"""Install the "Gideon models" panel on the HA host. `sudo python3`, standard library only + ha_usage_cards.py in the same directory.

  files           install this directory's custom_components/gideon_models into /config (old one moved to backup) and append a
                  `gideon_models:` block to the end of configuration.yaml (left alone if present)
  secret          read one line (the API key) from stdin into gideon_models_authorization in secrets.yaml (the value is never printed)

Backs up to /config/agent_backups/gideon_models_<time>/ before changing; re-reads and compares before replacing configuration.yaml / secrets.yaml
(no replace if someone saved in between). Run `ha core check` afterwards; a new integration needs a core restart to load.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

from ha_usage_cards import atomic_write, as_text, read_snapshot

CONFIG = Path("/config")
STAGE = Path(__file__).resolve().parent
NAME = "gideon_models"
REQUIRED = ("__init__.py", "core.py", "manifest.json", "panel.js")
SECRET_KEY = "gideon_models_authorization"
BLOCK = """
# Gideon models panel (Gideon repo services/ha_model_panel)
gideon_models:
  api_url: http://10.0.1.6:18766
  api_authorization: !secret gideon_models_authorization
  usage_url: http://10.0.1.6:8765/status
  usage_authorization: !secret ai_usage_authorization
"""


def backup_dir(config: Path) -> Path:
    """A new directory each time (mkdtemp is 700): reinstall / retry in the same second won't collide."""
    parent = config / "agent_backups"
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{NAME}_{time.strftime('%Y%m%d_%H%M%S')}_", dir=parent))


def _install_files(source: Path, target: Path, files: list[str]) -> None:
    """Write all new files under random names first (exclusive create, never following a symlink elsewhere), swap atomically only once all are written:
    a disk write failure leaves live files untouched; being killed mid-swap misses only a few renames, rerun to finish."""
    staged: list[tuple[str, Path]] = []
    try:
        for name in files:
            fd, fresh = tempfile.mkstemp(dir=target, prefix=name + ".", suffix=".new")
            staged.append((fresh, target / name))
            with os.fdopen(fd, "wb") as fh:
                os.fchmod(fh.fileno(), 0o644)
                fh.write((source / name).read_bytes())
        for fresh, final in staged:
            os.replace(fresh, final)
    finally:
        for fresh, _ in staged:
            Path(fresh).unlink(missing_ok=True)


def _replace(path: Path, edit, backup: Path) -> bool:
    """Read -> edit -> back up -> atomic swap (verify it is still the version read). `edit(text)` returning None = no change."""
    real, raw, sig = read_snapshot(str(path))
    new = edit(as_text(raw))
    if new is None:
        return False
    copy = backup / path.name
    with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
        fh.write(raw)
    atomic_write(str(path), new, expect=(real, raw, sig))
    return True


def _append(text: str, block: str) -> str:
    """Append to the end of the document; if there is an end marker `...`, insert before it (HA cannot parse keys after it)."""
    end = re.search(r"^\.\.\.(?:[ \t\r].*)?$", text, re.M)
    head, tail = (text[:end.start()], text[end.start():]) if end else (text, "")
    return head.rstrip("\n") + "\n" + block.rstrip("\n") + "\n" + tail


def patch_config(text: str) -> str | None:
    if re.search(r"^gideon_models:", text, re.M):
        return None
    return _append(text, BLOCK)


def patch_secrets(text: str, token: str) -> str | None:
    line = f'{SECRET_KEY}: "Bearer {token}"'
    # replace indented continuation lines too (block scalar / multi-line quotes): replacing only the first line leaves the old value and the file won't parse
    pattern = re.compile(rf"^{SECRET_KEY}:.*(?:\n(?:[ \t\r]*\n)*[ \t]+\S.*)*", re.M)
    found = pattern.search(text)
    if found:
        return None if found.group(0) == line else pattern.sub(lambda _: line, text, count=1)
    return _append(text, line)


def install_files(config: Path = CONFIG, stage: Path = STAGE) -> dict:
    source = stage / "custom_components" / NAME
    files = sorted(p.name for p in source.iterdir() if p.is_file())
    if missing := sorted(set(REQUIRED) - set(files)):      # incomplete staging -> change nothing (otherwise live files would be deleted)
        raise ValueError(f"staging directory lacks {', '.join(missing)}; nothing changed")
    target = config / "custom_components" / NAME
    if linked := [str(p) for p in (target.parent, target) if p.is_symlink()]:   # root must not write / delete through links
        raise ValueError(f"{', '.join(linked)} is a symlink; nothing changed")
    backup = backup_dir(config)
    if target.exists():
        shutil.copytree(target, backup / NAME, ignore=shutil.ignore_patterns("__pycache__"))
    target.mkdir(parents=True, exist_ok=True)
    _install_files(source, target, files)
    for old in target.iterdir():
        if old.is_file() and old.name not in files:
            old.unlink()
    changed = _replace(config / "configuration.yaml", patch_config, backup)
    same = all((target / f).read_bytes() == (source / f).read_bytes() for f in files)
    present = patch_config((config / "configuration.yaml").read_text(encoding="utf-8")) is None
    return {"files": files, "config_changed": changed, "backup": str(backup), "verified": same and present}


def install_secret(token: str, config: Path = CONFIG) -> dict:
    token = token.strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{16,}", token):
        raise ValueError("stdin is not a key (nothing read / bad format); nothing changed")
    path = config / "secrets.yaml"
    backup = backup_dir(config)
    changed = _replace(path, lambda text: patch_secrets(text, token), backup)
    ok = patch_secrets(path.read_text(encoding="utf-8"), token) is None
    return {"secret_changed": changed, "backup": str(backup), "verified": ok}


def main(argv: list[str]) -> int:
    if argv == ["files"]:
        result = install_files()
    elif argv == ["secret"]:
        result = install_secret(sys.stdin.readline())
    else:
        print(__doc__)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
