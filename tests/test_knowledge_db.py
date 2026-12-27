# -*- coding: utf-8 -*-
"""Knowledge cards in the NAS gideon DB: migration, full import + comparison, rev guard against concurrent
overwrites, offline outbox replay, read-side cache, cross-host visibility (written on one host, recalled on another
immediately). The DB is always a throwaway PG from tests/pgtmp.py (⛔ never the real NAS).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import backlogdb as BD
from gideon.dev import knowledge as K
from gideon.dev import knowledgedb as KD

REPO = C.REPO_ROOT

ALL_MIGRATIONS = [n for n, _, _ in BD.migrations()]


@pytest.fixture
def mdb(pgdb):
    """A freshly migrated DB (incl. 0008_knowledge.sql) → (cluster, db name)."""
    c, name = pgdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == [] and pending == ALL_MIGRATIONS
    return c, name


def mk(tmp_path, mdb, host="mac", user="gideon_rw", outbox_dir=None, root=None) -> K.Store:
    """One "host"'s knowledge Store: gideon_rw for reads/writes, local cache in root/knowledge, outbox in tmp."""
    c, name = mdb
    root = root or tmp_path / f"repo-{host}"
    root.mkdir(exist_ok=True)
    db = KD.Db(c.pg(user, name), "gideon", host)
    return K.Store(root, db=db, outbox=BD.Outbox(outbox_dir or tmp_path / f"outbox-{host}"))


def dead_db(host="mac") -> KD.Db:
    return KD.Db(BD.Pg(["/nonexistent/no-such-pg-client"]), "gideon", host)


# ---------------- tables (created by the shared backlog migration chain) ----------------

def test_knowledge_table_and_apply_function_exist_after_shared_migration(mdb):
    # Fails if 0008 didn't create the tables / created them wrong (out of sync with the backlog_sql chain)
    c, name = mdb
    admin = c.pg("gideon_admin", name)
    assert admin.run("SELECT to_regclass('gideon.knowledge') IS NOT NULL;").strip() == "t"
    assert admin.run("SELECT to_regclass('gideon.knowledge_ops') IS NOT NULL;").strip() == "t"
    assert admin.run("SELECT count(*) FROM gideon.knowledge;").strip() == "0"


def test_rw_can_write_ro_cannot(mdb, tmp_path):
    # Fails if grants.sql doesn't let gideon_rw write knowledge tables / gideon_ro can write
    c, name = mdb
    st = mk(tmp_path, mdb)
    c1 = st.add(expert="gideon-ha", slug="ro-rw-probe", kind="fact", title="t", summary="s")
    ro = KD.Db(c.pg("gideon_ro", name), "gideon", "mac")
    assert ro.row(KD.card_id(c1.expert, c1.slug))["title"] == "t"
    with pytest.raises(BD.SqlError):
        ro.apply("op-ro", 0, K.to_row(K.Card(slug="x", expert="gideon-ha", kind="fact", title="t", summary="s",
                                              verified="2026-10-20", path=Path("knowledge/gideon-ha/x.md"))), "add")


# ---------------- full import + row-by-row comparison ----------------

def test_import_every_real_knowledge_card_and_compare_field_by_field(mdb, tmp_path, capsys):
    # Fails if a card isn't imported / any field differs from its file after import / a re-run writes twice
    src = REPO / K.DIR
    files = sorted(src.glob("*/*.md"))
    if not files:
        pytest.skip("no files in knowledge/ (already on the DB); the next test covers import regressions with a sample")
    root = tmp_path / "repo"
    shutil.copytree(src, root / K.DIR)
    st = mk(tmp_path, mdb, root=root)
    assert K.cmd_db(st, "import", execute=False) == 0
    assert f"to import {len(files)}" in capsys.readouterr().out
    assert K.cmd_db(st, "import", execute=True) == 0
    assert "identical" in capsys.readouterr().out
    assert K.compare(st) == []
    rows = {r["id"]: r for r in st.db.rows()}
    assert len(rows) == len(files)
    for f in sorted((root / K.DIR).glob("*/*.md")):
        card = K.parse(root, f)
        cid = KD.card_id(card.expert, card.slug)
        assert K.to_row(K.from_row(rows[cid])) == K.to_row(card)
    assert K.cmd_db(st, "import", execute=True) == 0          # re-run: everything identical, nothing written
    assert f"identical {len(files)}" in capsys.readouterr().out


def test_import_never_overwrites_a_different_row_and_compare_reports_it(mdb, tmp_path, capsys):
    root = tmp_path / "repo"
    files_st = K.Store(root, db=None)
    a = files_st.add(expert="gideon-ha", slug="kelvin-removed", kind="pitfall", title="A",
                     summary="kelvin parameter removed")
    st = mk(tmp_path, mdb, root=root)
    assert K.cmd_db(st, "import", execute=True) == 0
    assert K.compare(st) == []
    mk(tmp_path, mdb, "server").update(expert=a.expert, slug=a.slug, title="changed on server")
    assert K.cmd_db(st, "import", execute=True) == 1
    out = capsys.readouterr().out
    assert "not overwriting" in out and "fields differ" in out
    assert st.db.row(KD.card_id(a.expert, a.slug))["title"] == "changed on server"


# ---------------- rev guard against concurrent overwrites ----------------

def test_stale_rev_update_is_rejected_without_touching_the_row(mdb, tmp_path):
    # Fails if a write with a stale rev lands (overwriting someone else's change)
    m, s = mk(tmp_path, mdb, "mac"), mk(tmp_path, mdb, "server")
    a = m.add(expert="gideon-ha", slug="concurrent-card", kind="fact", title="original title", summary="original summary")
    row = m.db.row(KD.card_id(a.expert, a.slug))
    s.update(expert=a.expert, slug=a.slug, title="server changed first")
    stale_op = m._op("update", a.expert, a.slug, title="mac with stale version", kind=None, summary=None, tags=None,
                     body=None, verified="2026-10-20")
    stale = K.apply_op(K.from_row(row), stale_op)
    assert m.db.apply("op-stale", row["rev"], K.to_row(stale), "update") == ("conflict", 2)
    now = m.db.row(KD.card_id(a.expert, a.slug))
    assert now["title"] == "server changed first" and now["rev"] == 2


def test_same_uid_applied_once(mdb, tmp_path):
    # Fails if the DB function doesn't dedupe by op uid (replay / resend writes again)
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-ha", slug="dedup-card", kind="fact", title="t", summary="s")
    row = st.db.row(KD.card_id(a.expert, a.slug))
    op = st._op("update", a.expert, a.slug, title="once", kind=None, summary=None, tags=None, body=None,
               verified="2026-10-20")
    new = K.apply_op(K.from_row(row), op)
    assert st.db.apply(op["uid"], 1, K.to_row(new), "update") == ("applied", 2)
    again = K.apply_op(K.from_row(st.db.row(KD.card_id(a.expert, a.slug))), op)
    assert st.db.apply(op["uid"], 2, K.to_row(again), "update") == ("dup", None)
    assert st.db.row(KD.card_id(a.expert, a.slug))["rev"] == 2


def test_cas_gives_up_after_max_tries_and_writes_nothing(mdb, tmp_path, monkeypatch):
    m = mk(tmp_path, mdb)
    a = m.add(expert="gideon-ha", slug="always-raced", kind="fact", title="t", summary="s")
    monkeypatch.setattr(m.db, "apply", lambda *a_, **k: ("conflict", 99))
    with pytest.raises(K.KnowledgeError, match="lost the race"):
        m.update(expert=a.expert, slug=a.slug, title="cannot change")
    assert m.outbox.pending() == []


# ---------------- updates (add / update verbs) ----------------

def test_update_only_touches_given_fields(mdb, tmp_path):
    # Fails if update clears fields it wasn't given (tags / body silently wiped)
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-calendar", slug="partial-update-card", kind="pitfall", title="original title",
              summary="original summary", tags=["a", "b"], body="original body")
    got = st.update(expert=a.expert, slug=a.slug, title="new title")
    assert got.title == "new title" and got.summary == "original summary" and got.tags == ("a", "b") and got.body == "original body"
    assert st.db.row(KD.card_id(a.expert, a.slug))["title"] == "new title"


def test_update_missing_card_rejected(mdb, tmp_path):
    st = mk(tmp_path, mdb)
    with pytest.raises(K.KnowledgeError, match="no knowledge card|knowledge add first"):
        st.update(expert="gideon-ha", slug="never-existed", title="x")


def test_add_duplicate_rejected_in_db_mode(mdb, tmp_path):
    st = mk(tmp_path, mdb)
    st.add(expert="gideon-ha", slug="dup-add-card", kind="fact", title="t", summary="s")
    with pytest.raises(K.KnowledgeError, match="already exists"):
        st.add(expert="gideon-ha", slug="dup-add-card", kind="fact", title="t2", summary="s2")


def test_add_without_body_round_trips_through_db_without_a_fake_diff(mdb, tmp_path):
    # Fails if an add without --body-file stores an empty string while render() fills the template skeleton:
    # the DB body then differs from the render→parse round trip and `knowledge db compare` reports a bogus diff.
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-ha", slug="no-body-card", kind="fact", title="t", summary="s")
    assert K.cmd_db(st, "compare") == 0           # right after add, DB and local cache must be identical
    row = st.db.row(KD.card_id(a.expert, a.slug))
    reparsed = K.parse(st.root, st.root / a.path)
    assert K.to_row(K.from_row(row)) == K.to_row(reparsed)


def test_add_with_trailing_whitespace_body_round_trips_without_a_fake_diff(mdb, tmp_path):
    # Fails if a non-empty body with surrounding whitespace (typical for --body-file, files end with \n) is
    # stored raw: it differs from the render→parse round trip (parse() strips) and compare reports a bogus diff.
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-ha", slug="trailing-ws-body-card", kind="fact", title="t", summary="s",
              body="## Symptom\n\nreal content\n\n")
    assert K.cmd_db(st, "compare") == 0
    row = st.db.row(KD.card_id(a.expert, a.slug))
    assert row["body"] == "## Symptom\n\nreal content"      # surrounding whitespace normalised
    reparsed = K.parse(st.root, st.root / a.path)
    assert K.to_row(K.from_row(row)) == K.to_row(reparsed)


def test_title_with_embedded_newline_round_trips_through_toml(mdb, tmp_path):
    # Fails if render() leaves literal newlines in title/summary unescaped: invalid single-line TOML strings,
    # and parse() of the cache file raises TOMLDecodeError.
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-ha", slug="multiline-title-card", kind="fact",
              title="line one\nline two", summary="summary also\nwraps")
    reparsed = K.parse(st.root, st.root / a.path)      # must not raise TOMLDecodeError
    assert reparsed.title == "line one\nline two" and reparsed.summary == "summary also\nwraps"
    assert K.cmd_db(st, "compare") == 0


def test_add_duplicate_rejected_while_offline_via_outbox_overlay(mdb, tmp_path):
    # Fails if offline add() doesn't check the cache / outbox for the same card: two offline adds would both
    # "succeed" (both claim, both let commits through) and the duplicate is only rejected later on replay.
    on = mk(tmp_path, mdb)
    off = K.Store(on.root, db=dead_db(), outbox=on.outbox)
    off.add(expert="gideon-ha", slug="offline-dup-card", kind="fact", title="first", summary="s")
    with pytest.raises(K.KnowledgeError, match="already exists"):
        off.add(expert="gideon-ha", slug="offline-dup-card", kind="fact", title="second", summary="s2")


# ---------------- offline outbox ----------------

def test_update_queues_behind_an_existing_pending_op_for_the_same_card(mdb, tmp_path, monkeypatch):
    # Fails if update() writes online while an older op for the same card is still queued (e.g. get()'s sync()
    # exited early on a brief disconnect): replaying the older op later would overwrite the newer value. The new
    # update must queue behind it.
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-ha", slug="queue-order-card", kind="fact", title="original title", summary="s")
    pending_op = st._op("update", a.expert, a.slug, title="older queued change", kind=None, summary=None,
                        tags=None, body=None, verified="2026-10-19")
    st.outbox.put(pending_op)              # simulate: this older op hasn't been flushed yet
    real_sync = st.sync
    # update()'s internal get() calls sync() first — simulate that call exiting early on a brief disconnect
    # (the real DB stays reachable here); later st.sync() is called for real.
    monkeypatch.setattr(st, "sync", lambda: (0, 0, 1))
    got = st.update(expert=a.expert, slug=a.slug, title="newer change")
    monkeypatch.setattr(st, "sync", real_sync)
    assert st.notice      # queued (went through _park, not an online write)
    assert st.db.row(KD.card_id(a.expert, a.slug))["title"] == "original title"   # DB unchanged so far
    assert len(st.outbox.pending()) == 2
    assert st.sync() == (2, 0, 0)
    assert st.db.row(KD.card_id(a.expert, a.slug))["title"] == "newer change"   # replayed in order; the newest wins


def test_get_overlays_outbox_when_db_is_reachable_but_row_not_found_yet(mdb, tmp_path, monkeypatch):
    # Fails if get() reports "missing" when the DB is reachable but the row isn't there yet, without overlaying
    # the outbox: sync() stops early when an earlier op can't reach the DB, so a later add can still be queued.
    # That would reject updates to the queued card and let a duplicate add through.
    on = mk(tmp_path, mdb)
    blocked = on.add(expert="gideon-ha", slug="blocked-ahead-card", kind="fact", title="t1", summary="s1")
    off = K.Store(on.root, db=on.db, outbox=on.outbox)
    # Put two ops into the shared outbox by hand instead of add() (which would write online at once); we want
    # the "queued, sync() hasn't reached it yet" state.
    op1 = off._op("update", blocked.expert, blocked.slug, title="head of queue, will fail", kind=None, summary=None,
                 tags=None, body=None, verified="2026-10-20")
    op2 = off._op("add", "gideon-ha", "queued-behind-blocked-card", kind="fact", title="queued behind",
                 summary="s2", tags=[], body="", verified="2026-10-20")
    off.outbox.put(op1)
    off.outbox.put(op2)
    real_try_apply = off._try_apply
    calls = []

    def flaky_try_apply(op):
        calls.append(op)
        if len(calls) == 1:
            raise BD.Unreachable("head op cannot reach the DB this time")
        return real_try_apply(op)
    monkeypatch.setattr(off, "_try_apply", flaky_try_apply)
    got = off.get("gideon-ha", "queued-behind-blocked-card")   # get() calls sync() internally first
    assert got.title == "queued behind" and off.source == "cache"
    assert len(off.outbox.pending()) == 2   # neither flushed (first failed and stopped the loop, second never reached)


def test_commit_or_queue_uses_the_same_outbox_lock_as_sync(mdb, tmp_path, monkeypatch):
    # Fails if _commit_or_queue (producer: write online vs queue, plus _park's persist + claim) runs without the
    # lock sync() (consumer) uses: another process could fail the op and "revoke" a claim that doesn't exist
    # yet, leaving an unrevokable claim, or invalidate the "queued ops for this card?" check. Both sides must
    # go through the same _outbox_lock().
    st = mk(tmp_path, mdb)
    calls = []
    real_lock = st._outbox_lock

    def tracking_lock():
        calls.append(1)
        return real_lock()
    monkeypatch.setattr(st, "_outbox_lock", tracking_lock)
    st.add(expert="gideon-ha", slug="shared-lock-card", kind="fact", title="t", summary="s")
    # add() takes the lock at least twice: once in get()'s sync(), once in _commit_or_queue's check + write —
    # counting only get()'s would miss a regression where _commit_or_queue is unlocked.
    assert len(calls) >= 2


def test_sync_is_serialized_by_an_outbox_level_lock(mdb, tmp_path):
    # Fails without cross-process mutual exclusion: the outbox is shared by worktrees and sync()'s `blocked` set
    # only lives for one call, so another process could replay a later op onto an unrelated card. sync() must
    # hold an outbox-level fcntl lock so only one process flushes at a time.
    import fcntl
    st = mk(tmp_path, mdb)
    st.add(expert="gideon-ha", slug="lock-probe-card", kind="fact", title="t", summary="s")   # runs sync() internally
    lock_path = st.outbox.dir / ".sync.lock"
    assert lock_path.is_file()
    with open(lock_path, "a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)   # simulate another process running sync()
        with open(lock_path, "a+") as probe, pytest.raises(BlockingIOError):
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)   # this one really has to wait


def test_park_does_not_claim_if_the_outbox_write_itself_fails(mdb, tmp_path, monkeypatch):
    # Fails if _park() claims before outbox.put() succeeds: if put() fails (disk full, permissions) nothing is
    # saved, yet a claim would let the knowledge-sync commit gate pass.
    from gideon.dev import claims as CL
    monkeypatch.setenv("GIDEON_SESSION", "test-session")
    off = K.Store(tmp_path / "repo", db=dead_db(), outbox=on_outbox_that_always_fails(tmp_path))
    with pytest.raises(OSError):
        off.add(expert="gideon-ha", slug="outbox-write-fails-card", kind="fact", title="t", summary="s")
    assert not CL.is_claimed(off.root, "knowledge/gideon-ha/outbox-write-fails-card.md")


def on_outbox_that_always_fails(tmp_path) -> BD.Outbox:
    class BrokenOutbox(BD.Outbox):
        def put(self, op):
            raise OSError("simulated disk full / permission problem")
    return BrokenOutbox(tmp_path / "broken-outbox")


def test_cache_writes_are_atomic_via_tmp_and_rename(mdb, tmp_path, monkeypatch):
    # Fails if _write_cache/_cache_one overwrite cache files with write_text() (open+truncate+write, not atomic):
    # concurrent knowledge commands could read truncated frontmatter. Must be tmp + rename.
    st = mk(tmp_path, mdb)
    written_paths = []
    real_write_text = Path.write_text

    def spy_write_text(self, *a, **k):
        written_paths.append(self)
        return real_write_text(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", spy_write_text)
    a = st.add(expert="gideon-ha", slug="atomic-write-card", kind="fact", title="t", summary="s")
    cache_path = st.dir / a.expert / f"{a.slug}.md"
    assert cache_path.is_file()
    assert all(p != cache_path for p in written_paths)   # never writes the final name directly; always tmp then rename
    assert not list(st.dir.glob(f"{a.expert}/*.tmp"))    # no tmp left behind after rename


def test_offline_add_shows_in_view_and_replays_exactly_once(mdb, tmp_path):
    on = mk(tmp_path, mdb)
    on.items()
    off = K.Store(on.root, db=dead_db(), outbox=on.outbox)
    got = off.add(expert="gideon-ha", slug="offline-card", kind="howto", title="written on a plane", summary="s")
    assert "outbox" in off.notice
    view = off.get(got.expert, got.slug)
    assert view.title == "written on a plane" and off.source == "cache"
    assert on.db.row(KD.card_id(got.expert, got.slug)) is None    # source of truth unchanged so far
    back = K.Store(on.root, db=on.db, outbox=on.outbox)
    assert back.sync() == (1, 0, 0)
    assert back.sync() == (0, 0, 0)
    assert back.get(got.expert, got.slug).title == "written on a plane" and back.source == "db"


def test_sync_revokes_the_claim_of_an_op_that_never_actually_succeeded(tmp_path, mdb, monkeypatch):
    # Fails if the optimistic claim made by _park() survives when replay proves the op really failed (e.g. an
    # offline add of a card that already exists in the DB): it would keep passing unrelated commits for 24h.
    from gideon.dev import claims as CL
    monkeypatch.setenv("GIDEON_SESSION", "test-session")
    on = mk(tmp_path, mdb)
    on.add(expert="gideon-ha", slug="secretly-exists-card", kind="fact", title="already remote", summary="s")
    # Another host (fresh cache, never saw this card) creates the same card offline — the offline pre-check
    # can't see it, so it parks.
    off = K.Store(tmp_path / "repo-fresh", db=dead_db(), outbox=on.outbox)
    off.add(expert="gideon-ha", slug="secretly-exists-card", kind="fact", title="created offline", summary="s2")
    assert CL.is_claimed(off.root, "knowledge/gideon-ha/secretly-exists-card.md")
    # A third worktree flushes it (outbox is shared, claim ledgers are per worktree) — revocation must go to
    # off.root, which parked it, not the worktree running sync().
    syncer = K.Store(tmp_path / "repo-syncer", db=on.db, outbox=on.outbox)
    assert syncer.sync() == (0, 1, 0)                              # real conflict on replay → rejected
    assert not CL.is_claimed(off.root, "knowledge/gideon-ha/secretly-exists-card.md")   # claim revoked
    assert not CL.is_claimed(syncer.root, "knowledge/gideon-ha/secretly-exists-card.md")  # not revoked in the wrong place


def test_sync_blocks_queued_ops_for_a_card_whose_earlier_op_really_failed(tmp_path, mdb, monkeypatch):
    # Fails if, after an offline add that is doomed to conflict, a queued update for the same card is still
    # replayed: it would land on someone else's existing card. Once the add fails, later ops for that card must
    # be rejected too.
    from gideon.dev import claims as CL
    monkeypatch.setenv("GIDEON_SESSION", "test-session")
    on = mk(tmp_path, mdb)
    on.add(expert="gideon-ha", slug="chained-conflict-card", kind="fact", title="already remote", summary="s")
    off = K.Store(tmp_path / "repo-fresh", db=dead_db(), outbox=on.outbox)
    off.add(expert="gideon-ha", slug="chained-conflict-card", kind="fact", title="created offline", summary="s2")
    off.update(expert="gideon-ha", slug="chained-conflict-card", title="changed again offline")
    assert len(off.outbox.pending()) == 2
    syncer = K.Store(tmp_path / "repo-syncer", db=on.db, outbox=on.outbox)
    assert syncer.sync() == (0, 2, 0)                   # both rejected, not add failed / update succeeded
    assert len(off.outbox.failed()) == 2
    assert on.db.row(KD.card_id("gideon-ha", "chained-conflict-card"))["title"] == "already remote"  # not polluted
    assert not CL.is_claimed(off.root, "knowledge/gideon-ha/chained-conflict-card.md")


def test_sync_refreshes_claim_at_the_claimed_root_not_the_syncing_store(tmp_path, mdb, monkeypatch):
    # Fails if sync() refreshes the claim under self.root instead of op["claimed_root"]: the original worktree's
    # claim would expire and fail the knowledge-sync gate. is_claimed ignores timestamps, so compare them
    # directly.
    from gideon.dev import claims as CL
    monkeypatch.setenv("GIDEON_SESSION", "test-session")
    on = mk(tmp_path, mdb)
    off = K.Store(tmp_path / "repo-fresh", db=dead_db(), outbox=on.outbox)
    got = off.add(expert="gideon-ha", slug="refresh-at-right-root-card", kind="fact", title="t", summary="s")
    path = str(got.path)
    before = CL.ledgers(off.root)["test-session"][path]
    syncer = K.Store(tmp_path / "repo-syncer", db=on.db, outbox=on.outbox)
    assert syncer.sync() == (1, 0, 0)
    after = CL.ledgers(off.root)["test-session"][path]
    assert after > before                                     # refreshed in the worktree that parked it
    assert CL.ledgers(syncer.root) == {}                       # the syncing worktree's ledger is untouched


def test_offline_add_and_later_sync_both_record_a_claim(tmp_path, mdb, monkeypatch):
    # Fails if an offline add writes the outbox without a claim: commitgate's knowledge-sync gate
    # (claims.claimed_under) would treat a real knowledge write as "not synced".
    from gideon.dev import claims as CL
    monkeypatch.setenv("GIDEON_SESSION", "test-session")   # conftest clears it; _claim() records nothing without a session
    on = mk(tmp_path, mdb)
    on.items()
    off = K.Store(on.root, db=dead_db(), outbox=on.outbox)
    got = off.add(expert="gideon-ha", slug="offline-claim-card", kind="howto", title="t", summary="s")
    assert CL.claimed_under(on.root, "knowledge/gideon-ha/")      # claimed at offline time, not after the flush
    back = K.Store(on.root, db=on.db, outbox=on.outbox)
    assert back.sync() == (1, 0, 0)
    assert CL.claimed_under(on.root, f"knowledge/{got.expert}/")  # claim still present after the flush (timestamp refreshed)


def test_sync_does_not_resurrect_a_claim_already_consumed_by_a_commit(tmp_path, mdb, monkeypatch):
    # Fails if sync() mints a new claim after a commit already consumed the offline claim (release /
    # release_if_unchanged removed the key): one knowledge sync could then satisfy an unrelated commit.
    from gideon.dev import claims as CL
    monkeypatch.setenv("GIDEON_SESSION", "test-session")
    on = mk(tmp_path, mdb)
    on.items()
    off = K.Store(on.root, db=dead_db(), outbox=on.outbox)
    got = off.add(expert="gideon-ha", slug="consumed-before-sync-card", kind="howto", title="t", summary="s")
    path = str(got.path)
    CL.claim(on.root, "test-session", ["progress.md"])   # another claim in the same session keeps the ledger file non-empty
    assert CL.is_claimed(on.root, path)
    CL.release(on.root, [path])             # simulate: a commit passed on this claim and commitgate consumed it
    assert not CL.is_claimed(on.root, path)
    back = K.Store(on.root, db=on.db, outbox=on.outbox)
    assert back.sync() == (1, 0, 0)         # the flush itself still lands
    assert not CL.is_claimed(on.root, path)    # but the claim is not re-issued


def test_sync_rechecks_applied_before_failing_a_raced_shared_outbox_add(mdb, tmp_path, monkeypatch):
    # Fails if a lost race on the shared outbox (both worktrees saw applied(uid) == False, the loser got
    # "already exists") is moved to outbox-failed without re-checking the uid — a normal flush reported as rejected.
    on = mk(tmp_path, mdb)
    a = on.add(expert="gideon-ha", slug="raced-shared-outbox-card", kind="fact", title="t", summary="s")
    op = on._op("add", a.expert, a.slug, kind=a.kind, title=a.title, summary=a.summary, tags=[], body="",
               verified=a.verified)
    # Simulate: another worktree already flushed this uid (knowledge_ops has it, card `a` exists), but this
    # Store's first applied(uid) check (top of the sync() loop) misses it; the re-check in the except branch sees it.
    on.db.pg.run(f"INSERT INTO gideon.knowledge_ops (uid, item_id, verb, rev, host) VALUES "
                 f"({BD.lit(op['uid'])}, {BD.lit(KD.card_id(a.expert, a.slug))}, 'add', 1, 'other-worktree');")
    on.outbox.put(op)
    real_applied = on.db.applied
    calls = []

    def flaky_applied(uid):
        calls.append(uid)
        return False if len(calls) == 1 else real_applied(uid)
    monkeypatch.setattr(on.db, "applied", flaky_applied)
    assert on.sync() == (1, 0, 0)        # must not be misjudged as (0, 1, 0)
    assert on.outbox.failed() == [] and on.outbox.pending() == []


def test_sync_leaves_op_pending_when_the_recheck_itself_cannot_reach_the_db(mdb, tmp_path, monkeypatch):
    # Fails if the applied(uid) re-check in the "already exists" branch can't reach the DB and the op is failed
    # anyway: the truth is unknown, so it must stay pending and be checked next time (as with the outer
    # Unreachable/UnknownOutcome handling).
    on = mk(tmp_path, mdb)
    a = on.add(expert="gideon-ha", slug="recheck-unreachable-card", kind="fact", title="t", summary="s")
    op = on._op("add", a.expert, a.slug, kind=a.kind, title=a.title, summary=a.summary, tags=[], body="",
               verified=a.verified)   # same name as an existing card → _try_apply raises KnowledgeError
    on.outbox.put(op)
    real_applied = on.db.applied
    calls = []

    def flaky_applied(uid):
        calls.append(uid)
        if len(calls) == 1:
            return False    # first check at the top of the loop is normal (proceeds to _try_apply → KnowledgeError)
        raise BD.Unreachable("network dropped during the re-check")   # only the re-check in the except branch fails
    monkeypatch.setattr(on.db, "applied", flaky_applied)
    assert on.sync() == (0, 0, 1)                 # must not be misjudged as (0, 1, 0)
    assert on.outbox.failed() == [] and len(on.outbox.pending()) == 1
    monkeypatch.setattr(on.db, "applied", real_applied)
    assert on.sync() == (0, 1, 0)                 # after recovery the re-check works: a real conflict, so it fails


def test_unknown_outcome_that_actually_landed_is_not_applied_twice(mdb, tmp_path, monkeypatch):
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-ha", slug="unknown-outcome-card", kind="fact", title="t", summary="s")
    real_apply = st.db.apply

    def landed_then_lost(*a_, **k):
        real_apply(*a_, **k)
        raise BD.UnknownOutcome("ssh dropped mid-way")
    monkeypatch.setattr(st.db, "apply", landed_then_lost)
    st.update(expert=a.expert, slug=a.slug, title="only once")
    assert "outcome unknown" in st.notice and len(st.outbox.pending()) == 1
    monkeypatch.setattr(st.db, "apply", real_apply)
    assert st.sync() == (1, 0, 0)
    assert st.db.row(KD.card_id(a.expert, a.slug))["title"] == "only once"
    assert st.db.row(KD.card_id(a.expert, a.slug))["rev"] == 2    # not replayed a second time (not 3)


# ---------------- cross-host visibility (acceptance: server recalls a card just written on "mac") ----------------

def test_card_written_on_one_host_is_immediately_recalled_from_another(mdb, tmp_path):
    # Fails if each host's Store only sees its own cache (no shared source of truth), or needs a git sync to see it
    mac = mk(tmp_path, mdb, host="mac")
    server = mk(tmp_path, mdb, host="server", root=tmp_path / "repo-server-separate")
    mac.add(expert="gideon-ha", slug="written-on-mac", kind="pitfall", title="pitfall just written on the MacBook",
           summary="HA parameter issue found on the mac", tags=["ha"])
    assert any(c.slug == "written-on-mac" for c in server.items())
    assert server.get("gideon-ha", "written-on-mac").title == "pitfall just written on the MacBook"


def test_rows_filtered_by_expert_does_not_pull_other_experts(mdb, tmp_path):
    st = mk(tmp_path, mdb)
    st.add(expert="gideon-ha", slug="ha-only-card", kind="fact", title="t", summary="s")
    st.add(expert="gideon-nas", slug="nas-only-card", kind="fact", title="t2", summary="s2")
    only_ha = st.db.rows("gideon-ha")
    assert {r["slug"] for r in only_ha} == {"ha-only-card"}


# ---------------- read-side cache ----------------

def test_cache_mirrors_db_and_offline_read_says_so(mdb, tmp_path):
    st = mk(tmp_path, mdb)
    a = st.add(expert="gideon-ha", slug="cache-mirror-card", kind="fact", title="t", summary="s")
    st.items()
    assert (st.dir / a.expert / f"{a.slug}.md").is_file()
    off = K.Store(st.root, db=dead_db(), outbox=st.outbox)
    assert any(c.slug == a.slug for c in off.items()) and off.source == "cache"
    assert "last synced" in off.warning


def test_write_cache_never_deletes_a_git_tracked_file_not_yet_imported(mdb, tmp_path):
    # Fails if the stale-cache cleanup deletes a card another session `git add`-ed the old way, in a worktree
    # that has already synced once (.synced_at exists, so the "never synced" guard doesn't apply).
    root = tmp_path / "repo"
    root.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
          "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, env=env)
    st = mk(tmp_path, mdb, root=root)
    st.items()                                       # sync once to write .synced_at
    assert (st.dir / ".synced_at").is_file()
    # simulate: another session added a card to knowledge/ the old way and git-added it (no db import yet)
    extra = st.dir / "gideon-ha" / "added-the-old-way.md"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text('+++\nslug = "added-the-old-way"\nexpert = "gideon-ha"\nkind = "fact"\n'
                     'title = "t"\nsummary = "s"\nverified = "2026-10-20"\n+++\nbody\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", str(extra.relative_to(root))], check=True, env=env)
    st.items()                                        # refresh the cache again — the regression would delete it here
    assert extra.is_file()
    assert "tracked by git" in st.warning


def test_sql_error_on_read_is_not_mistaken_for_offline(pgdb, tmp_path):
    c, name = pgdb
    st = K.Store(tmp_path / "r", db=KD.Db(c.pg("gideon_rw", name), "gideon", "mac"),
                outbox=BD.Outbox(tmp_path / "ob"))
    with pytest.raises(K.KnowledgeError, match="reading the knowledge DB failed"):
        st.items()


# ---------------- CLI (real bin/gideon-dev knowledge path, not Store directly) ----------------

def db_root(tmp_path, mdb, monkeypatch) -> Path:
    """A temp repo root with config/backlog.toml; pg_for points at the throwaway DB (gideon_rw)."""
    c, name = mdb
    root = tmp_path / "repo-db"
    (root / "config").mkdir(parents=True)
    shutil.copy(REPO / BD.CONFIG, root / BD.CONFIG)
    monkeypatch.setenv(BD.STORE_ENV, "")
    monkeypatch.setattr(BD, "pg_for", lambda conf, host, admin=False, runner=None, **kw: c.pg("gideon_rw", name))
    return root


def test_cli_recall_and_list_print_stale_cache_warning_when_db_unreachable(mdb, tmp_path, monkeypatch, capsys):
    # Fails if recall/list use a throwaway Store (module-level K.recall()/K.load()), so the "reading the cache"
    # warning never reaches stderr when the DB is unreachable and stale results look current.
    # --no-embed: recall by default connects to friday's embeddings (blocked by the outbound seal).
    from gideon.dev import cli as DCLI
    root = db_root(tmp_path, mdb, monkeypatch)
    monkeypatch.setattr(C, "REPO_ROOT", root)
    K.Store(root).add(expert="gideon-ha", slug="cli-stale-cache-card", kind="fact", title="t", summary="s")
    monkeypatch.setattr(BD, "pg_for", lambda conf, host, admin=False, runner=None, **kw: BD.Pg(["/nonexistent/no-such-pg-client"]))
    assert DCLI.main(["knowledge", "recall", "t", "--expert", "gideon-ha", "--no-embed"]) == 0
    err = capsys.readouterr().err
    assert "unreachable" in err and "cache" in err
    assert DCLI.main(["knowledge", "list", "--expert", "gideon-ha"]) == 0
    err = capsys.readouterr().err
    assert "unreachable" in err and "cache" in err


def test_add_bad_kind_writes_no_card_file_and_retry_is_not_already_exists(tmp_path):
    """Validation (kind etc.) runs first and writes nothing on failure; a retry still reports the validation error,
    not "already exists"."""
    st = K.Store(tmp_path, db=None)
    kw = dict(expert="gideon-dev", slug="bad-kind-card", title="t", summary="s")
    for _ in range(2):
        with pytest.raises(K.KnowledgeError, match="kind must be one of"):
            st.add(kind="bogus", **kw)
    assert not (tmp_path / "knowledge" / "gideon-dev" / "bad-kind-card.md").exists()
    st.add(kind="fact", **kw)      # succeeds on the first try once corrected
