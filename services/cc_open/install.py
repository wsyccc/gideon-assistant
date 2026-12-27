#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Install the three entry scripts into Raycast's script directory (run by hand on the MacBook; originals are backed up and can be restored as they were).

    bin/gideon-python services/cc_open/install.py                  # back up → replace with symlinks into this repo
    bin/gideon-python services/cc_open/install.py --restore <backup dir>
Touches only the three file names cc-mac.sh / cc-server.sh / cc-rusty.sh, nothing else in the directory.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "raycast"
NAMES = ("cc-mac.sh", "cc-server.sh", "cc-rusty.sh")
DEST = "~/.raycast-scripts"
BACKUPS = "~/.local/state/gideon/cc_open/backup"


def _link(target: str, path: Path) -> None:
    # make the symlink inside a fresh temp dir and move it over: never a fixed temp name (it would delete someone's file of that name)
    with tempfile.TemporaryDirectory(dir=str(path.parent), prefix=".gideon-") as box:
        tmp = Path(box) / path.name
        tmp.symlink_to(target)
        os.replace(tmp, path)


@contextlib.contextmanager
def _only_one(dest: Path):
    """Install / restore with the script directory held exclusively (lock on the directory itself, no file added): its state is only read inside the lock."""
    fd = os.open(str(dest), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _made_for(keep: Path) -> str:
    """Which script directory this backup was made for (older backups did not record it = the default directory)."""
    try:
        return (keep / "dest.txt").read_text(encoding="utf-8")
    except FileNotFoundError:
        return os.path.realpath(os.path.expanduser(DEST))


def _earlier(backups: Path, name: str, ours: str, dest: Path) -> tuple:
    """For an entry already pointing into this repo, its original is in an earlier backup of the same script directory → (record, backup dir); (None, None) if not found."""
    for keep in sorted((p for p in backups.glob("*") if (p / "manifest.json").is_file()), reverse=True):
        try:
            if _made_for(keep) != os.path.realpath(dest):
                continue
            was = json.loads((keep / "manifest.json").read_text(encoding="utf-8")).get(name)
        except (OSError, ValueError):     # one stopped mid-write: nothing had been replaced then, skip
            continue
        if was and was.get("link") != ours:
            return was, keep
    return None, None


def install(dest: Path, backups: Path, source: Path = SOURCE, stamp: str = "") -> Path | None:
    """Return the backup dir; all three already pointing into this repo → do nothing, return None (a rerun must not back itself up as the original)."""
    dest.mkdir(parents=True, exist_ok=True)
    with _only_one(dest):
        return _install(dest, backups, source, stamp)


def _install(dest: Path, backups: Path, source: Path, stamp: str) -> Path | None:
    todo = [n for n in NAMES if not ((dest / n).is_symlink() and os.readlink(dest / n) == str(source / n))]
    if not todo:
        return None
    missing = [n for n in NAMES if not (source / n).is_file()]
    if missing:
        raise FileNotFoundError("entry scripts missing from the repo: %s" % ", ".join(missing))
    done = {n: _earlier(backups, n, str(source / n), dest) for n in NAMES if n not in todo}
    keep = _new_backup(backups, stamp)
    record = {}
    for name, (was, older) in done.items():     # left by a half-done install: carry the originals into this backup so it alone can restore everything
        if was:
            record[name] = was
            if (older / name).is_file():
                shutil.copy2(older / name, keep / name)
    for name in todo:
        old = dest / name
        record[name] = {"link": os.readlink(old)} if old.is_symlink() else {"file": old.exists()}
        if old.is_symlink():
            if old.is_file():                   # restoring a symlink needs only the link path; keep a content copy if possible
                with contextlib.suppress(OSError):
                    shutil.copy2(old, keep / name)
        elif old.exists():
            shutil.copy2(old, keep / name)
    (keep / "dest.txt").write_text(os.path.realpath(dest), encoding="utf-8")
    part = keep / "manifest.json.part"          # the manifest appears complete last, only then is the script directory touched
    part.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(part, keep / "manifest.json")
    for name in todo:
        _link(str(source / name), dest / name)
    return keep


def _new_backup(backups: Path, stamp: str) -> Path:
    """Create a never-used backup dir; number onwards when two script directories are installed in the same second."""
    backups.mkdir(parents=True, exist_ok=True)
    name = stamp or time.strftime("%Y%m%d-%H%M%S")
    for n in range(1, 100):
        keep = backups / (name if n == 1 else "%s-%02d" % (name, n))   # zero-padded: sorting by name is chronological
        try:
            keep.mkdir()
            return keep
        except FileExistsError:
            if stamp:
                raise
    raise FileExistsError("out of backup directory names: %s" % (backups / name))


def restore(keep: Path, dest: Path) -> list:
    """Restore from the backup manifest: symlinks relinked, files get their content back, ones that did not exist are removed."""
    with _only_one(dest):
        return _restore(keep, dest)


def _restore(keep: Path, dest: Path) -> list:
    record = json.loads((keep / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(record, dict) or set(record) - set(NAMES):
        raise ValueError("unknown file name in the backup manifest, nothing changed: %s" % keep)
    if _made_for(keep) != os.path.realpath(dest):
        raise ValueError("this backup belongs to %s, not restoring it onto %s" % (_made_for(keep), dest))
    gone = [n for n, was in record.items() if "link" not in was and was["file"] and not (keep / n).is_file()]
    if gone:                                  # check everything first: one missing means nothing is changed
        raise FileNotFoundError("backup lacks %s, nothing changed" % ", ".join(gone))
    for name, was in record.items():
        path = dest / name
        if "link" in was:
            _link(was["link"], path)
        elif was["file"]:
            fd, tmp = tempfile.mkstemp(dir=str(dest))   # brand-new file: never a fixed name (a leftover symlink would be written through into the repo)
            os.close(fd)
            try:
                shutil.copy2(keep / name, tmp)
                os.replace(tmp, path)         # swap only after a successful copy; on failure the old entry stays
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        else:
            path.unlink(missing_ok=True)
    return sorted(record)


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="install / restore the three Raycast entry scripts")
    ap.add_argument("--dest", default="", help="script directory (default %s; on restore defaults to the one recorded in the backup)" % DEST)
    ap.add_argument("--backups", default=BACKUPS)
    ap.add_argument("--restore", default="", help="backup directory")
    a = ap.parse_args(argv)
    if a.restore:
        keep = Path(os.path.expanduser(a.restore))
        dest = Path(os.path.expanduser(a.dest or _made_for(keep)))
        print("restored: %s" % ", ".join(restore(keep, dest)))
        return 0
    dest = Path(os.path.expanduser(a.dest or DEST))
    keep = install(dest, Path(os.path.expanduser(a.backups)))
    print("the three entries already point into this repo, unchanged" if keep is None else "installed; original entries backed up in %s" % keep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
