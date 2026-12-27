# -*- coding: utf-8 -*-
"""Backlog source of truth in the NAS gideon DB: migrations, full import + comparison, rev-based concurrency control,
offline outbox replay, read-side cache, dispatch / session-start reading the DB. The DB is always a throwaway PG started
by tests/pgtmp.py (never the real NAS); connection-error classification uses a fake runner.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import backlog as B
from gideon.dev import backlogdb as BD

REPO = C.REPO_ROOT
GOOD = "tests/test_x.py::test_y;实测:ran it on server, read-back state correct;知识: 无新知识 — test fixture has nothing to record"


# ---------------- fixtures ----------------

ALL_MIGRATIONS = [n for n, _, _ in BD.migrations()]   # read from the migrations dir, no hard-coded list (a hard-coded
                                                       # list once broke 19 tests on PG hosts after 0003 was added)


@pytest.fixture
def mdb(pgdb):
    """Freshly migrated DB -> (cluster, db name). Migrations run as gideon_admin (schema owner, not a superuser)."""
    c, name = pgdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == [] and pending == ALL_MIGRATIONS
    return c, name


def mk(tmp_path, mdb, host="mac", user="gideon_rw", outbox_dir=None, root=None) -> B.Backlog:
    """Backlog for one simulated host: reads/writes as gideon_rw, local cache in root/planning/backlog, outbox in tmp."""
    c, name = mdb
    root = root or tmp_path / f"repo-{host}"
    root.mkdir(exist_ok=True)
    db = BD.Db(c.pg(user, name), "gideon", host)
    return B.Backlog(root, db=db, outbox=BD.Outbox(outbox_dir or tmp_path / f"outbox-{host}"))


def dead_db(host="mac") -> BD.Db:
    """Unreachable DB: the psql binary does not exist -> Unreachable (same class as ssh / PG down on real hosts)."""
    return BD.Db(BD.Pg(["/nonexistent/no-such-pg-client"]), "gideon", host)


# ---------------- migrations / permissions ----------------

def test_migrate_dry_run_is_readonly_then_idempotent_and_refuses_tampered(pgdb, tmp_path):
    # Fails if: dry-run creates tables / re-running migrations executes them again / an edited applied migration still runs
    c, name = pgdb
    admin = c.pg("gideon_admin", name)
    assert BD.migrate(admin, execute=False) == (ALL_MIGRATIONS, [])
    assert admin.run("SELECT to_regclass('gideon.schema_migrations') IS NULL;").strip() == "t"
    assert BD.migrate(admin, execute=True) == (ALL_MIGRATIONS, [])
    assert BD.migrate(admin, execute=True) == ([], [])
    fake = tmp_path / "sql"
    shutil.copytree(BD.SQL_DIR, fake)
    first = ALL_MIGRATIONS[0]
    (fake / first).write_text((fake / first).read_text() + "\n-- edited\n")
    pending, problems = BD.migrate(admin, execute=True, sql_dir=fake)
    assert pending == [] and any("sha256" in p for p in problems)


def test_admin_is_not_superuser_rw_writes_ro_only_reads(mdb, tmp_path):
    # Fails if: migrations need a superuser / grants miss gideon_rw write access / gideon_ro can write / gideon_rw can delete rows
    c, name = mdb
    assert c.sql("gideon_admin", name, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user;").strip() == "f"
    it = mk(tmp_path, mdb).add("rw can create")
    ro = BD.Db(c.pg("gideon_ro", name), "gideon", "mac")
    assert ro.row(it.id)["title"] == "rw can create"
    with pytest.raises(BD.SqlError):
        ro.apply("op-ro", 0, B.item_row(B.Item(id="bl-00000001", title="x")), "add")
    with pytest.raises(BD.SqlError):
        c.sql("gideon_rw", name, f"DELETE FROM gideon.backlog WHERE id = '{it.id}';")


def test_cards_field_round_trips_through_db(mdb, tmp_path):
    # Fails if: migration 0002 did not add the cards column / recreated backlog_apply does not read/write it (card linkage is dead in DB mode)
    bl = mk(tmp_path, mdb)
    it = bl.add("with cards", cards=["alpha", "beta"])
    assert bl.db.row(it.id)["cards"] == ["alpha", "beta"]
    got = bl.transition(it.id, "cards", "gamma")
    assert got.cards == ["gamma"] and bl.db.row(it.id)["cards"] == ["gamma"]
    assert B.from_row(bl.db.row(it.id)).cards == ["gamma"]


def test_depends_on_preserved_when_old_client_payload_omits_the_key(mdb, tmp_path):
    # Fails if: a client without the depends_on field (its item_row() lacks the key) does an unrelated transition
    # (simulated here with note) on an existing item, and 0006's coalesce silently resets the stored dependencies to []
    # -- the item looks dependency-free and may be dispatched too early.
    bl = mk(tmp_path, mdb)
    code = bl.add("change code")
    ops = bl.add("change config", depends_on=[code.id])
    assert bl.db.row(ops.id)["depends_on"] == [code.id]
    row = bl.db.row(ops.id)
    old_payload = {k: v for k, v in row.items() if k not in ("rev", "depends_on")}   # old client does not know the field
    old_payload["notes"] = "note added by old client"
    out = bl.db.pg.run(
        f"SELECT {bl.db.schema}.backlog_apply({BD.lit('op-oldclient-note')}, {row['rev']}, "
        f"{BD.lit(json.dumps(old_payload, ensure_ascii=False))}::jsonb, {BD.lit('note')}, {BD.lit('oldclient')});"
    ).strip()
    assert out.startswith("applied:")
    assert bl.db.row(ops.id)["depends_on"] == [code.id]          # dependencies not cleared
    assert bl.db.row(ops.id)["notes"] == "note added by old client"      # other fields really updated (the call was not refused)


def test_depends_on_defaults_to_empty_for_old_client_adding_a_new_row(mdb, tmp_path):
    # New rows (p_base_rev=0) have no stored value to keep; an old client's payload without the key lands as [] without error
    bl = mk(tmp_path, mdb)
    row = B.item_row(B.Item(id="bl-01dc1e07", title="created by old client"))
    old_payload = {k: v for k, v in row.items() if k != "depends_on"}
    out = bl.db.pg.run(
        f"SELECT {bl.db.schema}.backlog_apply({BD.lit('op-oldclient-add')}, 0, "
        f"{BD.lit(json.dumps(old_payload, ensure_ascii=False))}::jsonb, {BD.lit('add')}, {BD.lit('oldclient')});"
    ).strip()
    assert out.startswith("applied:")
    assert bl.db.row("bl-01dc1e07")["depends_on"] == []


def test_db_constraints_reject_done_without_evidence(mdb):
    # Fails if: the DB layer does not enforce "done requires evidence" (writes bypassing Python must be blocked too)
    c, name = mdb
    db = BD.Db(c.pg("gideon_rw", name), "gideon", "mac")
    row = B.item_row(B.Item(id="bl-0000000a", title="x", status="done"))
    with pytest.raises(BD.SqlError):
        db.apply("op-x", 0, row, "add")


# ---------------- full import + per-item comparison ----------------

def test_import_every_real_backlog_file_and_compare_field_by_field(mdb, tmp_path, capsys):
    # Fails if: an item is not imported / any field differs from the file after import (log, acceptance, timestamps, auto) / re-import writes again
    src = REPO / B.DIR
    files = sorted(src.glob("*.toml"))
    if not files:                                   # repo already switched to the DB (files deleted): use the pre-switch copy in git
        pytest.skip("planning/backlog/ has no files (switched to DB); import regression covered by the next test's samples")
    root = tmp_path / "repo"
    shutil.copytree(src, root / B.DIR)
    bl = mk(tmp_path, mdb, root=root)
    assert B.cmd_db(bl, "import", execute=False) == 0
    assert "to import %d" % len(files) in capsys.readouterr().out
    assert B.cmd_db(bl, "import", execute=True) == 0
    assert "comparison: identical" in capsys.readouterr().out
    assert B.compare(bl) == []
    rows = {r["id"]: r for r in bl.db.rows()}
    assert len(rows) == len(files)
    for f in files:
        assert B.item_row(B.from_row(rows[f.stem])) == B.item_row(B.parse(f))
    assert B.cmd_db(bl, "import", execute=True) == 0          # re-run: everything already identical, nothing written
    assert f"identical {len(files)}" in capsys.readouterr().out


def test_import_never_overwrites_a_different_row_and_compare_reports_it(mdb, tmp_path, capsys):
    # Fails if: import overwrites a DB row with the same id but different content / compare reports identical
    root = tmp_path / "repo"
    files_bl = B.Backlog(root, db=None)
    a = files_bl.add("A", acceptance=["condition 1"], auto=True)
    files_bl.transition(a.id, "note", "multi-line\nnote \"quotes\" $q$ dollar ünïcode")
    bl = mk(tmp_path, mdb, root=root)
    assert B.cmd_db(bl, "import", execute=True) == 0
    assert B.compare(bl) == []
    mk(tmp_path, mdb, "server").transition(a.id, "start")      # another host changed the DB; local file unchanged
    assert B.cmd_db(bl, "import", execute=True) == 1
    out = capsys.readouterr().out
    assert "not overwriting" in out and "fields differ" in out
    assert bl.db.row(a.id)["status"] == "doing"


# ---------------- rev concurrency control ----------------

def test_stale_rev_write_is_rejected_without_touching_the_row(mdb, tmp_path):
    # Fails if: a write with a stale rev succeeds (overwriting someone else's change)
    m, s = mk(tmp_path, mdb, "mac"), mk(tmp_path, mdb, "server")
    it = m.add("concurrent")
    row = m.db.row(it.id)
    s.transition(it.id, "note", "server changed first")
    stale = B.apply_op(B.from_row(row), m._op("block", it.id, "mac holds stale version"))
    assert m.db.apply("op-stale", row["rev"], B.item_row(stale), "block") == ("conflict", 2)
    now = m.db.row(it.id)
    assert now["status"] == "open" and now["rev"] == 2 and now["log"][-1]["text"] == "note:server changed first"


def test_same_uid_is_applied_once_even_with_a_fresh_rev(mdb, tmp_path):
    # Fails if: the DB function does not dedupe by op uid (two hosts replaying the same outbox op / a resend with a new rev writes again)
    bl = mk(tmp_path, mdb)
    it = bl.add("dedupe")
    row = bl.db.row(it.id)
    op = bl._op("note", it.id, "once")
    new = B.apply_op(B.from_row(row), op)
    assert bl.db.apply(op["uid"], 1, B.item_row(new), "note") == ("applied", 2)
    again = B.apply_op(B.from_row(bl.db.row(it.id)), op)
    assert bl.db.apply(op["uid"], 2, B.item_row(again), "note") == ("dup", None)
    assert bl.db.row(it.id)["rev"] == 2 and bl.db.applied(op["uid"])


def test_concurrent_transitions_lose_no_update(mdb, tmp_path, monkeypatch):
    # Fails if: losing the race overwrites with a stale view (server's note lost) / fails without re-read and recompute
    m, s = mk(tmp_path, mdb, "mac"), mk(tmp_path, mdb, "server")
    it = m.add("race")
    real_row = m.db.row
    fired = []

    def row_then_race(item_id):             # after mac reads the row and before it writes, server changes it once
        r = real_row(item_id)
        if not fired:
            fired.append(1)
            s.transition(item_id, "note", "server got there first")
        return r
    monkeypatch.setattr(m.db, "row", row_then_race)
    m.transition(it.id, "start")
    got = s.get(it.id)
    assert got.status == "doing"
    assert [e["text"] for e in got.log][-2:] == ["note:server got there first", "start"]
    assert real_row(it.id)["rev"] == 3


def test_cas_gives_up_after_max_tries_and_writes_nothing(mdb, tmp_path, monkeypatch):
    # Fails if: endless loop when always losing the race / finally force-writes
    m = mk(tmp_path, mdb)
    it = m.add("always loses")
    monkeypatch.setattr(m.db, "apply", lambda *a, **k: ("conflict", 99))
    with pytest.raises(B.BacklogError, match="lost the race"):
        m.transition(it.id, "start")
    assert m.outbox.pending() == []


# ---------------- offline outbox ----------------

def test_offline_write_goes_to_outbox_shows_in_view_and_replays_exactly_once(mdb, tmp_path):
    # Fails if: unreachable errors out and loses the op / offline changes not visible / no replay after recovery / replayed twice (note appears twice)
    on = mk(tmp_path, mdb)
    it = on.add("offline edit")
    on.items()                                                 # refresh the cache once
    off = B.Backlog(on.root, db=dead_db(), outbox=on.outbox)
    got = off.transition(it.id, "note", "noted on a plane")
    assert "outbox" in off.notice and got.log[-1]["text"] == "note:noted on a plane"
    view = off.get(it.id)
    assert view.log[-1]["text"] == "note:noted on a plane" and off.source == "cache"
    assert "local cache" in off.warning and "outbox" in off.warning
    assert on.db.row(it.id)["rev"] == 1                         # source of truth unchanged yet
    back = B.Backlog(on.root, db=on.db, outbox=on.outbox)
    assert back.sync() == (1, 0, 0)
    assert back.sync() == (0, 0, 0)
    texts = [e["text"] for e in back.get(it.id).log]
    assert texts.count("note:noted on a plane") == 1 and back.source == "db"


def test_unknown_outcome_that_actually_landed_is_not_applied_twice(mdb, tmp_path, monkeypatch):
    # Fails if: the write landed but the client got no result -> replay writes again (uid dedupe broken)
    bl = mk(tmp_path, mdb)
    it = bl.add("unknown outcome")
    real_apply = bl.db.apply

    def landed_then_lost(*a, **k):
        real_apply(*a, **k)
        raise BD.UnknownOutcome("ssh dropped mid-way")
    monkeypatch.setattr(bl.db, "apply", landed_then_lost)
    bl.transition(it.id, "note", "only once")
    assert "outcome unknown" in bl.notice and len(bl.outbox.pending()) == 1
    monkeypatch.setattr(bl.db, "apply", real_apply)
    assert bl.sync() == (1, 0, 0)
    assert [e["text"] for e in bl.get(it.id).log].count("note:only once") == 1


def test_sync_rechecks_applied_before_failing_a_raced_shared_outbox_add(mdb, tmp_path, monkeypatch):
    # Fails if: two worktrees replay the same add concurrently and the loser, reading "already exists", is moved to
    # outbox-failed without re-checking the uid
    on = mk(tmp_path, mdb)
    off = B.Backlog(on.root, db=dead_db(), outbox=on.outbox)
    it = off.add("concurrent replay")
    (_, op), = on.outbox.pending()
    assert on.db.apply(op["uid"], 0, B.item_row(it), "add")[0] == "applied"   # the other side replayed first
    real = on.db.applied
    calls = []

    def flaky(uid):
        calls.append(uid)
        return False if len(calls) == 1 else real(uid)   # first call (top of loop) does not see it yet
    monkeypatch.setattr(on.db, "applied", flaky)
    assert on.sync() == (1, 0, 0)
    assert on.outbox.failed() == [] and on.outbox.pending() == []


def test_offline_add_replays_as_insert(mdb, tmp_path):
    # Fails if: an offline add is lost / the item is missing from the DB after replay
    on = mk(tmp_path, mdb)
    off = B.Backlog(on.root, db=dead_db(), outbox=on.outbox)
    it = off.add("offline create", priority="P1", acceptance=["a"])
    assert any(i.id == it.id for i in off.items())
    assert on.sync() == (1, 0, 0)
    assert B.from_row(on.db.row(it.id)) == it


def test_replay_that_no_longer_fits_moves_to_failed_and_is_loud(mdb, tmp_path):
    # Fails if: replay force-writes when the state machine forbids it (dropped elsewhere) / drops it silently / does not ask for a human
    on = mk(tmp_path, mdb)
    it = on.add("dropped elsewhere")
    on.items()
    off = B.Backlog(on.root, db=dead_db(), outbox=on.outbox)
    off.transition(it.id, "start")
    mk(tmp_path, mdb, "server").transition(it.id, "drop", "not doing it")
    assert on.sync() == (0, 1, 0)
    assert on.db.row(it.id)["status"] == "dropped"
    assert len(on.outbox.failed()) == 1
    on.items()
    assert "unreplayable" in on.warning


# ---------------- read-side cache ----------------

def test_cache_mirrors_db_and_offline_read_says_so(mdb, tmp_path):
    # Fails if: online reads do not refresh the cache / the cache keeps stale files the DB lacks / offline reads are not flagged as cache
    bl = mk(tmp_path, mdb)
    a = bl.add("one")
    bl.items()
    (bl.dir / "bl-deadbeef.toml").write_text(B.dumps(B.Item(id="bl-deadbeef", title="not in DB")))
    bl.items()
    assert sorted(p.stem for p in bl.dir.glob("*.toml")) == [a.id]
    assert B.parse(bl.dir / f"{a.id}.toml") == bl.get(a.id)
    off = B.Backlog(bl.root, db=dead_db(), outbox=bl.outbox)
    assert [i.id for i in off.items()] == [a.id] and off.source == "cache"
    assert "last synced" in off.warning


def test_cache_never_deletes_files_that_were_never_imported(mdb, tmp_path):
    # Fails if: running list once on an empty DB before migration deletes all not-yet-imported item files
    root = tmp_path / "repo"
    old = B.Backlog(root, db=None).add("pre-migration item")
    bl = mk(tmp_path, mdb, root=root)
    assert bl.items() == []
    assert (root / B.DIR / f"{old.id}.toml").exists() and "backlog db import" in bl.warning


def test_sql_error_on_read_is_not_mistaken_for_offline(pgdb, tmp_path):
    # Fails if: a missing table (not migrated) is treated as "unreachable" and the cache is read silently
    c, name = pgdb
    bl = B.Backlog(tmp_path / "r", db=BD.Db(c.pg("gideon_rw", name), "gideon", "mac"),
                   outbox=BD.Outbox(tmp_path / "ob"))
    with pytest.raises(B.BacklogError, match="reading backlog DB failed"):
        bl.items()


# ---------------- dispatch / session start read the DB ----------------

def db_root(tmp_path, mdb, monkeypatch) -> Path:
    """A temp repo root with config/backlog.toml; pg_for swapped for the throwaway DB (gideon_rw)."""
    c, name = mdb
    root = tmp_path / "repo-db"
    (root / "config").mkdir(parents=True)
    shutil.copy(REPO / BD.CONFIG, root / BD.CONFIG)
    monkeypatch.setenv(BD.STORE_ENV, "")
    monkeypatch.setattr(BD, "pg_for", lambda conf, host, admin=False, runner=None, **kw: c.pg("gideon_rw", name))
    return root


def test_dispatch_queue_and_verify_read_the_db_not_worktree_files(mdb, tmp_path, monkeypatch):
    # Fails if: dispatch still decides done from worktree item files (no file in the worktree = item unreadable) / the queue does not pick from the DB
    from gideon.dev import dispatch as D
    root = db_root(tmp_path, mdb, monkeypatch)
    bl = B.Backlog(root)
    assert bl.db is not None
    it = bl.add("work in DB", auto=True)
    wt = tmp_path / "wt"
    wt.mkdir()

    def git(where, *args):     # HEAD resolves and is on origin/main (the landed rule)
        return {"status": (0, ""), "fetch": (0, ""), "rev-parse": (0, "f" * 40), "merge-base": (0, "")}[args[0]]
    d = D.Dispatcher(root=root, config_dir=tmp_path / "cfg", git=git, notify=False)
    assert d.next_item().id == it.id
    assert d.verify(it.id, where=wt).problems[0].kind == D.NOT_DONE
    B.Backlog(root).transition(it.id, "done", GOOD)
    v = d.verify(it.id, where=wt)
    assert v.result == D.VERIFIED, v.detail


def test_session_start_backlog_lines_read_db_and_flag_cache(mdb, tmp_path, monkeypatch):
    # Fails if: session-start injection does not read the DB / does not say it is reading cache when the DB is unreachable
    from gideon.dev import hooks as H
    root = db_root(tmp_path, mdb, monkeypatch)
    monkeypatch.setattr(C, "REPO_ROOT", root)
    it = B.Backlog(root).add("visible at session start", priority="P0")
    lines = H._backlog_lines()
    assert any(it.id in ln for ln in lines) and not any("local cache" in ln for ln in lines)
    monkeypatch.setattr(BD, "pg_for", lambda conf, host, admin=False, runner=None, **kw: BD.Pg(["/nonexistent/no-such-pg-client"]))
    lines = H._backlog_lines()
    assert any(it.id in ln for ln in lines) and any("local cache" in ln for ln in lines)


def test_cli_offline_write_prints_outbox_notice(mdb, tmp_path, monkeypatch, capsys):
    # Fails if: the CLI swallows the "queued in outbox, not in DB" notice and the user thinks it was written
    from gideon.dev import cli as DCLI
    root = db_root(tmp_path, mdb, monkeypatch)
    monkeypatch.setattr(C, "REPO_ROOT", root)
    it = B.Backlog(root).add("cli")
    monkeypatch.setattr(BD, "pg_for", lambda conf, host, admin=False, runner=None, **kw: BD.Pg(["/nonexistent/no-such-pg-client"]))
    assert DCLI.main(["backlog", "note", it.id, "--text", "offline"]) == 0
    err = capsys.readouterr().err
    assert "outbox" in err and "local cache" in err


# ---------------- connection (pure functions + fake runner) ----------------

def _runner(rc=0, out="", err="", exc=None):
    def run(argv, **kw):
        run.calls.append((argv, kw))
        if exc:
            raise exc
        o = out
        if rc == 0 and not out:
            lines = kw["input"].splitlines()
            o = f"{lines[0].split(chr(39))[1]}\nx\n{lines[-1].split(chr(39))[1]}\n"
        return subprocess.CompletedProcess(argv, rc, o, err)
    run.calls = []
    return run


@pytest.mark.parametrize("kw,via_ssh,exc", [
    (dict(rc=255, err="ssh: connect to host alex.me port 5010: Operation timed out"), True, BD.Unreachable),
    (dict(rc=2, err='psql: error: connection to server at "10.0.1.5", port 5433 failed: Connection refused'),
     False, BD.Unreachable),
    (dict(rc=2, err="psql: error: no password supplied"), True, BD.Unreachable),
    (dict(rc=3, err='psql:<stdin>:2: ERROR:  relation "gideon.backlog" does not exist'), False, BD.SqlError),
    (dict(rc=2, err="server closed the connection unexpectedly"), False, BD.UnknownOutcome),
    (dict(exc=subprocess.TimeoutExpired("psql", 20)), False, BD.UnknownOutcome),
    (dict(exc=FileNotFoundError("psql")), False, BD.Unreachable),
    (dict(rc=0, out="motd only\n"), True, BD.UnknownOutcome),
])
def test_pg_error_classification(kw, via_ssh, exc):
    # Fails if: unreachable is treated as "unknown outcome" (or the reverse: a mid-way drop treated as "definitely not written" -> double write without uid check) / DB refusal treated as offline
    with pytest.raises(exc):
        BD.Pg(["psql"], via_ssh=via_ssh, runner=_runner(**kw)).run("SELECT 1;")


def test_pg_output_between_nonce_markers_only():
    # Fails if: ssh banners / other output leak into the result
    run = _runner()
    assert BD.Pg(["psql"], runner=run).run("SELECT 1;") == "x"


def test_get_by_full_id_is_immune_to_an_unrelated_bad_row(tmp_path):
    # Fails if: get() of an existing, valid item is broken by an unrelated row this process's validate() cannot parse.
    # Real case: an old process (not yet on new code) meets a kind newly written by another process; simulated here
    # with an unregistered expert (the DB has no CHECK on expert, only Python-side validate()). get() used to call
    # items() (read whole table, validate every row) and then filter by id in memory -- one unreadable row broke every
    # get() and made dispatch misjudge clean items.
    import json
    import subprocess

    good = B.Item(id="bl-00000001", title="good", created="t", updated="t")
    bad = B.Item(id="bl-00000002", title="bad (this process cannot recognize the expert)", expert="not-registered-anywhere",
                created="t", updated="t")
    good_row, bad_row = {**B.item_row(good), "rev": 1}, {**B.item_row(bad), "rev": 1}

    def run(argv, **kw):
        sql = kw["input"]
        nonce = sql.splitlines()[0].split("BEGIN-")[1].rstrip("';")
        if "WHERE b.id" in sql:
            body = json.dumps([good_row]) if good.id in sql else "[]"
        else:
            body = json.dumps([good_row, bad_row])          # rows(): both present, one unreadable by this process
        return subprocess.CompletedProcess(argv, 0, f"BEGIN-{nonce}\n{body}\nEND-{nonce}\n", "")

    db = BD.Db(BD.Pg(["psql"], runner=run), "gideon", "test")
    bl = B.Backlog(tmp_path, db=db, outbox=BD.Outbox(tmp_path / "outbox"))
    assert bl.get(good.id).id == good.id                    # full-id lookup queries that row directly, unaffected by the bad row
    with pytest.raises(B.BacklogError, match="expert"):
        bl.items()                                          # the full scan still raises, proving nothing is silently waved through
    with pytest.raises(B.BacklogError, match="0 matches"):
        bl.get("bl-ffffffff")                                # DB reachable and the id truly missing -> no second full scan


def test_transport_per_host_sql_on_stdin_no_secret_in_argv(monkeypatch):
    # Fails if: mac does not go via ssh server-remote / SQL or values land in argv (visible in ps, quote injection) / unregistered hosts get a guessed transport
    conf = BD.load_conf(REPO)
    monkeypatch.setenv(BD.STORE_ENV, "")
    conf = BD.load_conf(REPO)
    assert conf is not None and conf.dbname == "gideon" and conf.port == 5433
    run = _runner()
    mac = BD.pg_for(conf, "mac", runner=run)
    assert mac.via_ssh and mac.argv[:1] == ["ssh"] and "server-remote" in mac.argv and "BatchMode=yes" in mac.argv
    mac.run("SELECT 'it''s secret-ish value';")
    argv, kw = run.calls[0]
    assert "secret-ish" not in " ".join(argv) and "secret-ish" in kw["input"]
    assert not any("password" in a.lower() for a in argv)
    srv = BD.pg_for(conf, "server")
    assert srv.argv[0] == "/usr/bin/psql" and not srv.via_ssh and srv.env["PGCONNECT_TIMEOUT"] == "5"
    assert BD.pg_for(conf, "rusty").argv[0] == "/opt/homebrew/bin/psql"
    assert BD.pg_for(conf, "friday").argv[0] == "/opt/homebrew/opt/libpq/bin/psql"     # bl-0ba23bee: the friday dispatch host connects directly (libpq)
    with pytest.raises(BD.DbError, match="no entry for host"):
        BD.pg_for(conf, "nowhere")


def test_store_mode_resolution(tmp_path, monkeypatch):
    # Fails if: tests (pinned to file) connect to the DB / temp dirs (no config/backlog.toml) are treated as DB mode
    assert BD.load_conf(REPO) is None                     # conftest pins file
    assert B.Backlog(REPO).db is None
    monkeypatch.setenv(BD.STORE_ENV, "")
    assert BD.load_conf(tmp_path) is None
    assert BD.load_conf(REPO).user                        # the repo's real config: store = "db"
    monkeypatch.setenv(BD.STORE_ENV, "db")
    with pytest.raises(BD.DbError):
        BD.load_conf(tmp_path)


def test_lit_survives_dollar_quotes_and_injection():
    # Fails if: a value containing $tag$ / single quotes / semicolons can escape the literal
    nasty = "a'; DROP TABLE x; -- $q$ $$"
    q = BD.lit(nasty)
    tag = q[:q.index("$", 1) + 1]
    assert q == f"{tag}{nasty}{tag}" and tag not in nasty


def test_seal_still_blocks_psql_to_real_hosts(tmp_path):
    # Fails if: the psql hole opened for the throwaway PG is too wide (NAS / local PG service / non-temp-dir sockets also allowed)
    from tests.outbound import OutboundBlocked
    for argv in (["psql", "-h", "10.0.1.5", "-p", "5433", "-d", "gideon"], ["psql", "-d", "gideon"],
                 ["/usr/bin/psql", "-h", "/var/run/postgresql"], ["psql", "-h"]):
        with pytest.raises(OutboundBlocked):
            subprocess.run(argv, capture_output=True)
