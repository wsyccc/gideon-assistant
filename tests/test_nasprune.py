# -*- coding: utf-8 -*-
"""nasprune: 2-year cleanup of records on the Synology. rsync is faked (a local dir stands in for the Synology); real rsync semantics are covered by on-target verification.
The scheduled job nasprune-server must be mentioned per test_registry_coverage — this is where."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from gideon.dev import nasprune as N

NOW = time.mktime((2026, 10, 21, 0, 0, 0, 0, 0, 0))
OLD = NOW - 800 * N.DAY
NEW = NOW - 10 * N.DAY


def _mk(root: Path, rel: str, mt: float) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")
    os.utime(p, (mt, mt))


class FakeNas:
    """A local dir as the Synology: --list-only lists in rsync format; deletion removes per the `+ /<rel>` filter rules (never anything not named)."""

    def __init__(self, root: Path):
        self.root, self.calls, self.fail = root, [], False

    def __call__(self, args):
        self.calls.append(args)
        if self.fail:
            return 255, "", "ssh: no route"
        if "--list-only" in args:
            base = self.root / args[-1].split(":", 1)[1]
            if not base.is_dir():
                return 23, "", f'change_dir "{base}" failed: No such file or directory (2)'
            out = []
            for p in sorted(base.rglob("*")):
                t = time.gmtime(p.stat().st_mtime)
                out.append(f"{'drwxr-xr-x' if p.is_dir() else '-rw-r--r--'} {p.stat().st_size:>10,} "
                           f"{time.strftime('%Y/%m/%d %H:%M:%S', t)} {p.relative_to(base)}")
            return 0, "\n".join(out) + "\n", ""
        ff = next(a for a in args if a.startswith("--filter=")).split(". ", 1)[1]
        dst = self.root / args[-1].split(":", 1)[1]
        import shutil
        for ln in Path(ff).read_text().splitlines():
            if ln.startswith("+ /") and not ln.endswith("/***") and not ln.endswith("/"):
                t = dst / ln[3:].replace("\\", "")
                if t.is_dir():
                    shutil.rmtree(t)
                elif t.exists():
                    t.unlink()
        return 0, "", ""


@pytest.fixture
def nas(tmp_path):
    r = tmp_path / "nas"
    _mk(r, "memory/k.md", OLD)                                         # never cleaned
    _mk(r, "pg/dumps/a.dump", OLD)
    _mk(r, "hubs/h/x", OLD)
    _mk(r, "logs/gideon/server/svc/2024-01.log", OLD)
    _mk(r, "logs/gideon/server/svc/2026-10.log", NEW)
    _mk(r, "findings/backup/2024-01-01/f.bundle", OLD)
    _mk(r, "findings/backup/2026-10-20/f.bundle", NEW)
    _mk(r, "transcripts/personal/claude/mac/.c/projects/p/old.jsonl", OLD)
    _mk(r, "transcripts/personal/claude/mac/.c/projects/p/old/sub/t.txt", NEW - 5 * N.DAY)   # a new file in the sidecar dir → the whole session isn't expired
    _mk(r, "transcripts/personal/claude/mac/.c/projects/p/live2.jsonl", NEW)                  # new main file, old sidecar → also not expired
    _mk(r, "transcripts/personal/claude/mac/.c/projects/p/live2/sub/t.txt", OLD)
    _mk(r, "transcripts/personal/claude/mac/.c/projects/p/dead.jsonl", OLD)
    _mk(r, "transcripts/personal/claude/mac/.c/projects/p/dead/sub/t.txt", OLD)
    _mk(r, "transcripts/personal/claude/mac/.c/projects/p/live.jsonl", NEW)
    _mk(r, "transcripts/work/codex/mac/.codex/sessions/2024/01/r.jsonl", OLD)
    _mk(r, "artifacts/design/old.md", OLD)
    _mk(r, "artifacts/design/new.md", NEW)
    return r


def test_dry_run_lists_expired_units_and_deletes_nothing(nas):
    # Red when: dry-run mode really deletes something, or the criterion isn't "newest mtime in the whole tree"
    f = FakeNas(nas)
    rep = N.run_once(run=f, now=NOW, execute=False)
    keys = {c["unit"] for c in rep.candidates}
    assert keys == {"logs/gideon/server/svc/2024-01.log", "findings/backup/2024-01-01",
                    "transcripts/personal/claude/mac/.c/projects/p/dead.jsonl",
                    "transcripts/work/codex/mac/.codex/sessions/2024/01/r.jsonl", "artifacts/design/old.md"}
    assert (nas / "logs/gideon/server/svc/2024-01.log").exists() and rep.mode == "dry-run"
    assert not any("--filter" in " ".join(c) for c in f.calls)


def test_session_with_fresh_sidecar_is_kept(nas):
    # Red when: only the .jsonl's own mtime counts (sessions with new files in the tree get deleted)
    N.run_once(run=FakeNas(nas), now=NOW, execute=True, is_armed=True)
    assert (nas / "transcripts/personal/claude/mac/.c/projects/p/old.jsonl").exists()
    assert (nas / "transcripts/personal/claude/mac/.c/projects/p/old/sub/t.txt").exists()
    assert (nas / "transcripts/personal/claude/mac/.c/projects/p/live2/sub/t.txt").exists()


def test_execute_deletes_only_expired_and_reads_back(nas):
    # Red when: unexpired / forbidden things are deleted, or a session .jsonl and its same-named sidecar dir aren't deleted together
    rep = N.run_once(run=FakeNas(nas), now=NOW, execute=True, is_armed=True)
    assert rep.mode == "executed" and not rep.errors and len(rep.deleted) == 5
    p = nas / "transcripts/personal/claude/mac/.c/projects/p"
    assert not (p / "dead.jsonl").exists() and not (p / "dead").exists()
    assert (p / "live.jsonl").exists() and (nas / "artifacts/design/new.md").exists()
    assert not (nas / "logs/gideon/server/svc/2024-01.log").exists()
    for keep in ("memory/k.md", "pg/dumps/a.dump", "hubs/h/x", "findings/backup/2026-10-20/f.bundle"):
        assert (nas / keep).exists(), keep


def test_unarmed_execute_only_dry_runs(nas):
    # Red when: deletion happens without authorization (armed=false)
    rep = N.run_once(run=FakeNas(nas), now=NOW, execute=True, is_armed=False)
    assert rep.mode == "dry-run" and "not authorized" in rep.note and (nas / "artifacts/design/old.md").exists()


def test_committed_config_is_armed():
    # Red when: the repo switch is flipped back to false (real deletion has been authorized)
    assert N.armed() is True


def test_retention_floor_and_constant():
    # Red when: retention can slip below the floor
    assert N.RETENTION_DAYS == 730
    with pytest.raises(ValueError):
        N.run_once(run=lambda a: (0, "", ""), days=30)


def test_refuses_to_wipe_whole_scope(tmp_path):
    # Red when: deletion proceeds even though the whole scope expired (clock / listing error)
    r = tmp_path / "nas"
    _mk(r, "artifacts/design/a.md", OLD)
    _mk(r, "artifacts/design/b.md", OLD)
    rep = N.run_once(run=FakeNas(r), now=NOW, execute=True, is_armed=True)
    assert rep.errors and (r / "artifacts/design/a.md").exists() and not rep.deleted


def test_list_failure_reports_error_and_deletes_nothing(nas):
    # Red when: an unreachable Synology is read as "empty" / an exception blows up the whole round
    f = FakeNas(nas)
    f.fail = True
    rep = N.run_once(run=f, now=NOW, execute=True, is_armed=True)
    assert len(rep.errors) == len(N.SCOPES) and not rep.deleted


def test_readback_mismatch_is_error(nas):
    # Red when: readback after delete still finds them yet success is reported
    class NoDelete(FakeNas):
        def __call__(self, args):
            if any(a.startswith("--filter=") for a in args):
                return 0, "", ""
            return super().__call__(args)
    rep = N.run_once(run=NoDelete(nas), now=NOW, execute=True, is_armed=True)
    assert any("readback after delete still has" in e for e in rep.errors)


def test_registry_never_touches_forbidden_roots():
    # Red when: the registry includes forbidden areas such as memory / pg / models / hubs
    N.check_scopes()
    assert {"memory", "pg", "models", "hubs"} <= set(N.FORBIDDEN)
    with pytest.raises(ValueError):
        N.check_scopes((N.Scope("bad", "memory/x", N._parts_unit(1), "x"),))
    with pytest.raises(ValueError):
        N.filter_rules(["elsewhere/x"], "logs/gideon")


def test_filter_escapes_wildcards():
    # Red when: file names with [ ] * ? are treated as globs in filter rules and delete other files
    rules, _ = N.filter_rules(["logs/gideon/m/i/a[1]*.log"], "logs/gideon")
    assert "+ /m/i/a\\[1]\\*.log" in rules and rules[-1] == "- *"


def test_parse_list_handles_spaces_and_symlink():
    # Red when: file names with spaces / symlinks are parsed wrongly
    rows = N.parse_list("drwxr-xr-x          4 2024/01/02 03:04:05 .\n"
                        "-rw-r--r--      1,234 2024/01/02 03:04:05 a b.txt\n"
                        "lrwxrwxrwx          3 2024/01/02 03:04:05 l -> a b.txt\n")
    assert [r[0] for r in rows] == ["a b.txt", "l"]


def test_expired_helper_boundary():
    # Red when: the no-re-upload criterion disagrees with retention (off by one day)
    assert N.expired(NOW - 730 * N.DAY, NOW) and not N.expired(NOW - 729 * N.DAY, NOW)


def test_sessions_sync_skips_expired_session(tmp_path):
    # Red when: old sessions past retention are still uploaded back to the Synology by sessions sync (cleaned, then re-uploaded)
    from gideon.sessions import archive as A
    home = tmp_path
    d = home / "Personal" / "x"
    proj = home / ".claude_all" / "projects" / ("-" + str(d).replace("/", "-").lstrip("-"))
    proj.mkdir(parents=True)
    f = proj / "s1.jsonl"
    f.write_text('{"cwd": "%s"}\n' % d)
    os.utime(f, (OLD, OLD))
    called = []
    rep = A.sync(home, A.Index(tmp_path / "idx.json"), lambda c, b: called.append(c) or (0, "", ""), host="mac",
                 overrides={"s1": "personal"})
    assert rep.expired == 1 and not called and not rep.archived


def test_logship_skips_expired_record_files(tmp_path):
    # Red when: old record files past retention are still uploaded by logship
    from gideon.dev import logship as L
    old, new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old.write_text("x"), new.write_text("y")
    os.utime(old, (OLD, OLD))
    rec = L.Record("r", "t", "gideon-dev", "w", (str(tmp_path / "*.jsonl"),), "record", "any", "2y")
    got = L.record_files([rec], "server")
    assert [p.name for p in got["r"]] == ["new.jsonl"]


def test_subprocess_error_in_one_scope_does_not_abort_run(nas):
    # Red when: rsync timeout / failure to start (SubprocessError / OSError) blows up the whole round instead of being recorded as that scope's error
    import subprocess

    def boom(args):
        raise subprocess.TimeoutExpired("rsync", 1)
    rep = N.run_once(run=boom, now=NOW, execute=True, is_armed=True)
    assert len(rep.errors) == len(N.SCOPES) and not rep.deleted
