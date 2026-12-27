# -*- coding: utf-8 -*-
"""Dispatch state in the DB (manual docs/design/dispatch-state-db.md): claim / release in one transaction, only one of two machines claiming at once gets it,
neither side changes on a mid-transaction failure, no dispatch while the DB is down, one-time import of old files with read-back, non-dispatch hosts read the DB. DB = the throwaway PG from tests/pgtmp.py (⛔ never the real NAS).
"""
from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path

import pytest

from gideon.dev import backlog as B
from gideon.dev import backlogdb as BD
from gideon.dev import dispatch as D
from gideon.dev import dispatchdb as DS


@pytest.fixture(autouse=True)
def _fresh_state_cache(monkeypatch):
    """One state_store process cache per test (⛔ so the throwaway DB here does not leak into later tests on the same worker)."""
    monkeypatch.setattr(D, "_STATE", {})


@pytest.fixture
def mdb(pgdb):
    c, name = pgdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == [] and "0031_dispatch_state.sql" in pending
    return c, name


def store(mdb, host="friday") -> DS.Store:
    c, name = mdb
    return DS.Store(c.pg("gideon_rw", name), "gideon", host)


def backlog(tmp_path, mdb, host="friday") -> B.Backlog:
    c, name = mdb
    root = tmp_path / f"repo-{host}"
    root.mkdir(exist_ok=True)
    return B.Backlog(root, db=BD.Db(c.pg("gideon_rw", name), "gideon", host), outbox=BD.Outbox(tmp_path / f"ob-{host}"))


def start_row(bl: B.Backlog, it_id: str, host: str = "friday"):
    row = bl.db.row(it_id)
    cur = B.from_row(row)
    op = {"uid": BD.new_uid(), "verb": "start", "id": it_id, "text": "dispatch claim", "at": "2026-12-15T00:00:00+00:00",
          "host": host}
    return op["uid"], int(row["rev"]), B.item_row(B.apply_op(cur, op))


def sql(mdb, q: str) -> str:
    c, name = mdb
    return c.sql("gideon_admin", name, q).strip()


# ---------------- claim / release: one transaction ----------------

def test_claim_moves_backlog_to_doing_and_sets_current_together(mdb, tmp_path):
    # Red if: dispatch_claim writes only the current item and not the backlog (or the reverse) → the two disagree
    bl = backlog(tmp_path, mdb)
    it = bl.add("to dispatch")
    st = store(mdb)
    uid, rev, row = start_row(bl, it.id)
    assert st.claim(it.id, "s-1", {"agent": "gideon-dev"}, expect="open", uid=uid, base_rev=rev, row=row) == "claimed"
    assert bl.read_back(it.id).status == "doing"
    cur = st.current()
    assert cur["item"] == it.id and cur["session_id"] == "s-1" and cur["agent"] == "gideon-dev" and cur["host"] == "friday"
    assert st.release(it.id, "s-1", {"item": it.id, "result": "verified"}) == "released"
    assert st.current() is None
    assert [h["result"] for h in st.history(5)] == ["verified"]


def test_two_hosts_claiming_at_once_only_one_wins(mdb, tmp_path):
    # Red if: FOR UPDATE SKIP LOCKED / the current-item occupancy check is removed from dispatch_current → both machines claimed
    bl = backlog(tmp_path, mdb)
    a, b = bl.add("first"), bl.add("second")
    res: dict[str, str] = {}
    gate = threading.Barrier(2)

    def go(host, it_id):
        uid, rev, row = start_row(backlog(tmp_path, mdb, host), it_id, host)
        gate.wait()
        res[host] = store(mdb, host).claim(it_id, f"s-{host}", {}, expect="open", uid=uid, base_rev=rev, row=row,
                                           takeover=False, new=True)
    ts = [threading.Thread(target=go, args=("friday", a.id)), threading.Thread(target=go, args=("server", b.id))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(v == "claimed" for v in res.values()) == [False, True], res
    loser = next(h for h, v in res.items() if v != "claimed")
    assert res[loser] == "busy" or res[loser].startswith("busy:")
    statuses = {bl.read_back(a.id).status, bl.read_back(b.id).status}
    assert statuses == {"doing", "open"}           # the loser's backlog item untouched


def test_same_item_two_hosts_second_sees_busy(mdb, tmp_path):
    # Red if: claim succeeds while another host holds the current item / the backlog is changed twice
    bl = backlog(tmp_path, mdb)
    it = bl.add("same one")
    uid, rev, row = start_row(bl, it.id)
    assert store(mdb, "friday").claim(it.id, "s-f", {}, expect="open", uid=uid, base_rev=rev, row=row) == "claimed"
    uid2, rev2, row2 = start_row(bl, it.id, "server")
    got = store(mdb, "server").claim(it.id, "s-s", {}, expect="doing", uid=None, base_rev=rev2, row=None)
    assert got == f"busy:{it.id}"
    assert store(mdb).current()["session_id"] == "s-f"


def test_claim_failing_midway_changes_neither_side(mdb, tmp_path):
    # Red if: claim split into two writes (backlog first, then current item) → backlog already doing when the current-item step fails
    # an empty session id fails the CHECK on dispatch_current: this step is after backlog_apply, so the whole function must roll back
    bl = backlog(tmp_path, mdb)
    it = bl.add("fails midway")
    uid, rev, row = start_row(bl, it.id)
    with pytest.raises(BD.SqlError):
        store(mdb).claim(it.id, "", {}, expect="open", uid=uid, base_rev=rev, row=row)
    back = bl.db.row(it.id)
    assert back["status"] == "open" and back["rev"] == rev
    assert not bl.db.applied(uid)
    assert store(mdb).current() is None
    assert sql(mdb, "SELECT count(*) FROM gideon.dispatch_event WHERE kind = 'claim';") == "0"


def test_claim_with_stale_rev_writes_nothing(mdb, tmp_path):
    # Red if: the current item is written although rev does not match
    bl = backlog(tmp_path, mdb)
    it = bl.add("stale rev")
    uid, rev, row = start_row(bl, it.id)
    bl.transition(it.id, "note", "changed elsewhere first")
    got = store(mdb).claim(it.id, "s-1", {}, expect="open", uid=uid, base_rev=rev, row=row)
    assert got.startswith("conflict:")
    assert store(mdb).current() is None and bl.read_back(it.id).status == "open"


def test_claim_refuses_when_status_moved(mdb, tmp_path):
    # Red if: claimed although the caller saw open and the DB already has it blocked
    bl = backlog(tmp_path, mdb)
    it = bl.add("blocked by someone")
    bl.transition(it.id, "block", "person is stuck")
    assert store(mdb).claim(it.id, "s-1", {}, expect="open") == "conflict:blocked"
    assert store(mdb).current() is None


def test_drain_refuses_new_claim_but_not_repair_round(mdb, tmp_path):
    # Red if: a draining queue can still claim new items / a follow-up round of the current item is stopped by drain
    bl = backlog(tmp_path, mdb)
    it = bl.add("drain")
    st = store(mdb)
    st.set_drain(True, "manual pause")
    uid, rev, row = start_row(bl, it.id)
    assert st.claim(it.id, "s-1", {}, expect="open", uid=uid, base_rev=rev, row=row, new=True) == "drained"
    assert bl.read_back(it.id).status == "open"
    assert st.claim(it.id, "s-1", {}, expect="open", uid=uid, base_rev=rev, row=row, new=False) == "claimed"


def test_takeover_only_with_cross_host_lock(mdb, tmp_path):
    # Red if: a leftover current item (dead process) blocks the queue forever / another's current item can be taken without the cross-host lock
    bl = backlog(tmp_path, mdb)
    a, b = bl.add("the dead one"), bl.add("next one")
    uid, rev, row = start_row(bl, a.id)
    assert store(mdb, "server").claim(a.id, "s-old", {}, expect="open", uid=uid, base_rev=rev, row=row) == "claimed"
    uid, rev, row = start_row(bl, b.id)
    assert store(mdb).claim(b.id, "s-new", {}, expect="open", uid=uid, base_rev=rev, row=row) == f"busy:{a.id}"
    assert store(mdb).claim(b.id, "s-new", {}, expect="open", uid=uid, base_rev=rev, row=row, takeover=True) == "claimed"
    assert store(mdb).current()["item"] == b.id
    assert store(mdb, "server").release(a.id, "s-old", {"item": a.id, "result": "blocked"}) == "not_current"
    assert store(mdb).current()["item"] == b.id      # the old session's release does not clear the new item


def test_set_order_compare_and_swap(mdb):
    # Red if: dispatch_set_order does not compare base → two read-modify-writes overwrite each other
    st = store(mdb)
    assert st.set_order(["bl-00000001", "bl-00000002", "bl-00000001"])
    assert st.order() == ["bl-00000001", "bl-00000002"]
    assert not st.set_order(["bl-00000003"], base=["bl-00000001"])
    assert st.order() == ["bl-00000001", "bl-00000002"]
    assert st.set_order(["bl-00000003"], base=["bl-00000001", "bl-00000002"])
    assert st.order() == ["bl-00000003"]


# ---------------- one-time import ----------------

def write_old_files(sd: Path) -> None:
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "order.txt").write_text("bl-0000000a\n# comment\nbl-0000000b  # trailing note\nnot-an-id\n", encoding="utf-8")
    (sd / "drain").write_text("2026-12-15T01:02:03+00:00 manual pause\n", encoding="utf-8")
    (sd / "history.jsonl").write_text(
        json.dumps({"at": "2026-10-18T22:34:21+00:00", "item": "bl-0000000a", "result": "verified", "detail": "ok"}) +
        "\nthis line is broken\n\n" +
        json.dumps({"at": "2026-10-19T01:00:00+00:00", "item": "bl-0000000b", "result": "blocked"}) + "\n", encoding="utf-8")
    (sd / "events.jsonl").write_text(
        json.dumps({"at": "2026-12-15T23:21:25+00:00", "event": "engine_choice", "item": "bl-0000000a"}) + "\n", encoding="utf-8")


def test_import_files_once_reads_back_and_freezes(mdb, tmp_path):
    # Red if: import drops lines (bad lines lost) / renames despite wrong counts / imports a second time / the kept copy is writable
    sd = tmp_path / "dispatch"
    write_old_files(sd)
    st = store(mdb)
    assert not st.active()
    dry = st.import_files(sd, execute=False)
    assert dry.state == "dry-run" and dry.counts == {"order": 2, "history": 3, "events": 1, "drain": True}
    assert not st.active() and (sd / "order.txt").exists()
    rep = st.import_files(sd, execute=True)
    assert rep.state == "imported" and rep.problem == "", rep
    assert st.active()
    assert st.order() == ["bl-0000000a", "bl-0000000b"]
    assert st.drain_note() == "2026-12-15T01:02:03+00:00 manual pause"
    hist = st.history(10)
    assert [h.get("item") for h in hist] == ["bl-0000000a", "", "bl-0000000b"]
    assert hist[1]["raw"] == "this line is broken" and hist[0]["at"] == "2026-10-18T22:34:21+00:00"
    assert st.events(5)[0]["event"] == "engine_choice"
    for name in ("order.txt", "drain", "history.jsonl", "events.jsonl"):
        assert not (sd / name).exists()
        frozen = sd / f"{name}{DS.IMPORTED_SUFFIX}{rep.batch}"
        assert frozen.exists() and not (frozen.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    write_old_files(sd)                              # old files left elsewhere: never imported again
    again = st.import_files(sd, execute=True)
    assert again.state == "already" and again.batch == rep.batch
    assert (sd / "order.txt").exists() and len(st.history(10)) == 3


def test_import_rolls_back_whole_batch_on_error(mdb, tmp_path):
    # Red if: import is not one transaction → a mid failure leaves half (dispatch_mode row present = switched over but data incomplete)
    sd = tmp_path / "dispatch"
    write_old_files(sd)
    (sd / "order.txt").write_text("bl-0000000a\n", encoding="utf-8")
    st = store(mdb)
    sql(mdb, "ALTER TABLE gideon.dispatch_event ADD CONSTRAINT no_engine CHECK (kind <> 'engine_choice');")
    with pytest.raises(BD.SqlError):
        st.import_files(sd, execute=True)
    assert not st.active() and st.order() == [] and st.history(5) == []
    assert (sd / "order.txt").exists() and (sd / "history.jsonl").exists()


# ---------------- wiring: module functions / Dispatcher ----------------

@pytest.fixture
def live(mdb, monkeypatch):
    """A friday with dispatch state already in the DB: dispatch.state_store points at the throwaway DB."""
    st = store(mdb)
    st.import_files(Path("/nonexistent-dispatch-dir"), execute=True)      # empty import = switch to the DB
    assert st.active()
    monkeypatch.setattr(D, "state_store", lambda root=None, **kw: st)
    return st


def test_module_functions_read_and_write_db_not_files(live):
    # Red if: order / drain / events still read and write state-dir files (invisible to non-dispatch hosts)
    D.set_order(["bl-00000001"])
    D.set_drain(True, "manual pause")
    D.log_event("hello", item="bl-00000001")
    assert live.order() == ["bl-00000001"] and D.order_ids() == ["bl-00000001"]
    assert D.drained() and live.drain_note().endswith("manual pause")
    assert live.events(1)[0]["event"] == "hello"
    sd = D.state_dir()
    assert not (sd / "order.txt").exists() and not (sd / "drain").exists() and not (sd / "events.jsonl").exists()
    D.set_drain(False)
    assert not D.drained()


def test_order_read_modify_write_detects_other_host(live, mdb):
    # Red if: another machine changes the queue after the read under the lock and writing back overwrites it
    D.set_order(["bl-00000001"])
    with pytest.raises(D.OrderConflict):
        with D.order_lock():
            cur = D.order_ids()
            store(mdb, "server").set_order(cur + ["bl-00000009"])     # server inserts one in between
            D.set_order(cur + ["bl-00000002"])
    assert live.order() == ["bl-00000001", "bl-00000009"]


def test_status_on_non_dispatcher_reads_db(live, mdb, tmp_path):
    # Red if: status reads the local current.json / history.jsonl (empty or stale on non-dispatch hosts)
    bl = backlog(tmp_path, mdb, "friday")
    it = bl.add("dispatching")
    uid, rev, row = start_row(bl, it.id)
    live.claim(it.id, "s-1", {"agent": "gideon-dev"}, expect="open", uid=uid, base_rev=rev, row=row)
    store(mdb, "friday").add_history({"item": "bl-00000001", "result": "verified"})
    st = D.status()
    assert st["state"] == "db" and st["current"]["item"] == it.id and st["recent"][-1]["result"] == "verified"


def test_dispatcher_claim_and_release_go_through_db(live, mdb, tmp_path, monkeypatch):
    # Red if: the Dispatcher starts a session without claiming in the DB (backlog not doing / current empty), or wrap-up does not clear the current item / write history
    bl = backlog(tmp_path, mdb)
    it = bl.add("dispatch this")
    monkeypatch.setattr(D.Dispatcher, "backlog", property(lambda self: bl))
    d = D.Dispatcher(root=tmp_path, notify=False, sleep=lambda s: None)
    assert d._claim(it, "sess-1", {"agent": "gideon-dev", "engine": "claude"}) == ""
    assert bl.read_back(it.id).status == "doing" and live.current()["session_id"] == "sess-1"
    d._release(it.id, "sess-1", {"item": it.id, "result": "verified", "detail": "ok"})
    assert live.current() is None and live.history(1)[0]["result"] == "verified"
    other = bl.add("other")
    uid, rev, row = start_row(bl, other.id, "server")
    store(mdb, "server").claim(other.id, "s-srv", {}, expect="open", uid=uid, base_rev=rev, row=row)
    it2 = bl.add("third")
    why = d._claim(it2, "sess-2", {})
    assert other.id in why and d._halt and bl.read_back(it2.id).status == "open"


def _down_store():
    def boom(argv, **kw):
        raise FileNotFoundError("psql")
    return DS.Store(BD.Pg(["/nonexistent/psql"], runner=boom), "gideon", "friday")


def test_db_down_tick_stops_and_alerts_once(monkeypatch):
    # Red if: with the DB unreachable tick falls back to local files and dispatches / pushes the owner every beat
    down = _down_store()
    monkeypatch.setattr(D, "state_store", lambda root=None, **kw: down.active() and down)
    monkeypatch.setattr(D, "ensure_state_imported", lambda root=None, **kw: None)
    pushes = []
    monkeypatch.setattr(D.R, "push_passive", lambda *a, **k: pushes.append(a) or 0)
    spawned = []
    rc, msg = D.tick(1, spawn=lambda a: spawned.append(a) or 1)
    assert rc == 1 and "unreachable" in msg and not spawned
    rc, _ = D.tick(1, spawn=lambda a: spawned.append(a) or 1)
    assert rc == 1 and not spawned and len(pushes) == 1


def test_db_down_run_does_not_start_session(monkeypatch, tmp_path):
    # Red if: the queue still starts sessions while the DB is down
    down = _down_store()
    monkeypatch.setattr(D, "state_store", lambda root=None, **kw: down.active() and down)
    monkeypatch.setattr(D.R, "push_passive", lambda *a, **k: 0)
    d = D.Dispatcher(root=tmp_path, notify=False, xlock_factory=lambda: None)
    monkeypatch.setattr(D.Dispatcher, "dispatch_one", lambda self, i: pytest.fail("should not dispatch"))
    outs = d.run(max_items=3)
    assert len(outs) == 1 and outs[0].result == D.DEFERRED and "unreachable" in outs[0].detail


def test_ensure_state_imported_skips_while_queue_runs(mdb, tmp_path, monkeypatch):
    # Red if: import happens while the queue (old code) still writes the old files → writes after the import are lost
    import fcntl
    sd = D.state_dir()
    write_old_files(sd)
    st = store(mdb)
    monkeypatch.setattr(D.DS, "for_root", lambda root, host=None: st)
    with (sd / D.LOCK).open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        assert D.ensure_state_imported() is None
    assert not st.active() and (sd / "order.txt").exists()
    rep = D.ensure_state_imported()
    assert rep.state == "imported" and st.active() and not (sd / "order.txt").exists()
    assert D.ensure_state_imported() is None


def test_coord_reads_db_directly_on_non_dispatcher(live, monkeypatch):
    # Red if: once in the DB the coordinator on a non-dispatch host still forwards over ssh
    from gideon.coord import ops as CO
    from gideon.dev import dispatchhost as DH
    monkeypatch.setattr(DH, "forward", lambda *a, **k: pytest.fail("should not forward"))
    monkeypatch.setattr(DH, "forward_alias", lambda *a, **k: "friday-ssh")
    D.set_order(["bl-00000001"])
    assert CO.order_ids() == ["bl-00000001"]
    assert CO.queue_pause(True) == {"paused": True} and live.drain_note() is not None


def test_ensure_state_imported_waits_for_migration_and_survives_rejection(pgdb, mdb, tmp_path, monkeypatch):
    # Red if: tick raises when code landed first and 0031 is not migrated / crashes when the DB rejects the import instead of staying in file mode + alerting
    c, name = pgdb
    bare = DS.Store(c.pg("gideon_admin", c.new_db()), "gideon", "friday")       # new DB with no migrations
    sd = D.state_dir()
    write_old_files(sd)
    monkeypatch.setattr(D.DS, "for_root", lambda root, host=None: bare)
    assert D.ensure_state_imported() is None and (sd / "order.txt").exists()
    st = store(mdb)
    monkeypatch.setattr(D.DS, "for_root", lambda root, host=None: st)
    sql(mdb, "ALTER TABLE gideon.dispatch_event ADD CONSTRAINT no_engine CHECK (kind <> 'engine_choice');")
    pushes = []
    monkeypatch.setattr(D.R, "push_passive", lambda *a, **k: pushes.append(a) or 0)
    rep = D.ensure_state_imported()
    assert rep.state == "failed" and "回滚" in rep.problem and pushes
    assert not st.active() and (sd / "order.txt").exists()


# ---------------- review round 1 ----------------

def test_import_dedupes_order_like_the_queue_table(mdb, tmp_path):
    # Red if: order.txt has a duplicate id → the count check in the DB RAISEs and every tick fails to import
    sd = tmp_path / "dispatch"
    write_old_files(sd)
    (sd / "order.txt").write_text("bl-0000000a\nbl-0000000b\nbl-0000000a\n", encoding="utf-8")
    rep = store(mdb).import_files(sd, execute=True)
    assert rep.state == "imported" and rep.problem == "" and store(mdb).order() == ["bl-0000000a", "bl-0000000b"]


def test_tick_db_rejection_stops_and_alerts(monkeypatch):
    # Red if: tick crashes with a traceback and no alert when the DB refuses (SqlError, not unreachable)
    def rejected(root=None):
        raise BD.SqlError("ERROR:  permission denied for table dispatch_mode")
    monkeypatch.setattr(D, "ensure_state_imported", rejected)
    pushes = []
    monkeypatch.setattr(D.R, "push_passive", lambda *a, **k: pushes.append(a) or 0)
    rc, msg = D.tick(1, spawn=lambda a: pytest.fail("should not start the queue"))
    assert rc == 1 and pushes


def test_state_store_rejection_is_state_down(monkeypatch):
    # Red if: a SqlError from broken permissions / functions leaks to the CLI / coordinator (they only catch StateDown)
    def rej(argv, **kw):
        return __import__("subprocess").CompletedProcess(argv, 3, "", "ERROR:  permission denied for table dispatch_mode")
    bad = DS.Store(BD.Pg(["psql"], runner=rej), "gideon", "friday")
    monkeypatch.setattr(D.DS, "for_root", lambda root, host=None: bad)
    with pytest.raises(DS.StateDown):
        D.state_store()


def test_write_rechecks_mode_right_after_import(mdb, tmp_path, monkeypatch):
    # Red if: another process with "not imported" cached writes to the obsolete order.txt / drain right after the import (read-back reads the file too, lost silently)
    st = store(mdb)
    monkeypatch.setattr(D.DS, "for_root", lambda root, host=None: st)
    import time
    from gideon import config as C
    assert D.state_store() is None                      # caches "not imported"
    st.import_files(tmp_path / "nothing", execute=True)  # another process (tick) imported
    stale = (st, False, time.monotonic())
    D._STATE[D._state_key(C.REPO_ROOT)] = stale
    D.set_drain(True, "coordinator pause")
    D._STATE[D._state_key(C.REPO_ROOT)] = stale          # each of the two write entry points must check live
    D.set_order(["bl-00000001"])
    assert st.order() == ["bl-00000001"] and st.drain_note() is not None
    assert not (D.state_dir() / "order.txt").exists() and not (D.state_dir() / "drain").exists()


def test_move_to_in_db_keeps_manual_pause(live, monkeypatch):
    # Red if: drain is one shared row in the DB; move-to writes the migration note first, then reads "old host's prior drain" → reads its own note and finally lifts the manual pause
    from gideon.dev import dispatchhost as DH
    from types import SimpleNamespace as N
    monkeypatch.setattr(D, "dispatch_host", lambda: "friday")
    monkeypatch.setenv("GIDEON_HOST_ID", "friday")
    D.set_drain(True, "manual pause")

    def ssh(alias, argv, **kw):
        if argv == ["dispatch", "host"]:
            return N(returncode=0, stdout="friday  (this host server)\n", stderr="")
        if argv[:2] == ["dispatch", "status"]:
            return N(returncode=0, stdout=json.dumps({"running": False, "drain": D.drain_note()}), stderr="")
        if argv[:2] == ["dispatch", "drain"]:
            D.set_drain(True, argv[-1])                  # the old host writes the same row
            return N(returncode=0, stdout="drained", stderr="")
        raise AssertionError(argv)                       # no export-state once in the DB
    rep = DH.move_to("friday", "server", ssh=ssh, sleep=lambda s: None, me="friday")
    assert rep.ok, rep.text()
    assert D.drained() and live.drain_note().endswith("manual pause") and DH.MIGRATE_NOTE not in live.drain_note()


def test_claim_skip_does_not_count_as_failure(tmp_path, monkeypatch):
    # Red if: finding at claim time that the state was changed (DEFERRED, no session) counts as a failure / trips the breaker: three stop the queue and push the owner
    d = D.Dispatcher(root=tmp_path, notify=False)
    items = iter([B.Item(id=f"bl-0000000{i}", title="x") for i in range(1, 5)])
    monkeypatch.setattr(d, "next_item", lambda skip=(): next(items, None))
    monkeypatch.setattr(d, "_propagate_blocked_deps", lambda: None)
    monkeypatch.setattr(d, "_preflight", lambda xl, it: "")
    monkeypatch.setattr(d, "_breaker_check", lambda it, out: pytest.fail("should not reach the breaker"))

    def one(item_id):
        d._halt_with(f"claim {item_id}: status is already dropped", stop=False, item=item_id)
        return D.Outcome(item_id, D.DEFERRED, "status is already dropped")
    monkeypatch.setattr(d, "dispatch_one", one)
    outs: list = []
    d._run_locked(None, None, 10, outs)
    assert len(outs) == 4 and not d._stopped and not d._halt


# ---------------- review round 2 ----------------

def test_rmw_that_read_the_old_file_does_not_overwrite_db_queue(mdb, tmp_path, monkeypatch):
    # Red if: the read under the lock was of the pre-import files (even [] not recorded as seen) and the post-import write does not compare → the table is overwritten with only the new one
    st = store(mdb)
    monkeypatch.setattr(D.DS, "for_root", lambda root, host=None: st)
    sd = D.state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "order.txt").write_text("bl-0000000a\nbl-0000000b\n")
    with pytest.raises(D.OrderConflict):
        with D.order_lock():
            cur = D.order_ids()                                  # reads the file
            st.import_files(sd, execute=True)                    # switched to the DB after reading
            D.set_order(cur + ["bl-0000000c"])
    assert st.order() == ["bl-0000000a", "bl-0000000b"]


def test_import_waits_for_order_lock(mdb, monkeypatch):
    # Red if: import does not take the queue lock → an order.txt written between read and rename is swallowed by the rename
    st = store(mdb)
    monkeypatch.setattr(D.DS, "for_root", lambda root, host=None: st)
    sd = D.state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "order.txt").write_text("bl-0000000a\n")
    held, go = threading.Event(), threading.Event()

    def writer():
        with D.order_lock():
            held.set()
            go.wait(5)
            (sd / "order.txt").write_text("bl-0000000a\nbl-0000000b\n")     # late write under the lock
    t = threading.Thread(target=writer)
    t.start()
    held.wait(5)
    res = {}
    imp = threading.Thread(target=lambda: res.setdefault("rep", D.ensure_state_imported()))
    imp.start()
    imp.join(0.5)
    assert imp.is_alive()                                       # held back by the queue lock
    go.set()
    t.join(5)
    imp.join(10)
    assert res["rep"].state == "imported" and st.order() == ["bl-0000000a", "bl-0000000b"]


def test_claim_refuses_item_blocked_or_done_outside(live, mdb, tmp_path, monkeypatch):
    # Red if: an item just blocked / done elsewhere is still claimed and started (overrides a human decision)
    bl = backlog(tmp_path, mdb)
    a = bl.add("blocked by a person")
    bl.transition(a.id, "block", "person stuck")
    monkeypatch.setattr(D.Dispatcher, "backlog", property(lambda self: bl))
    d = D.Dispatcher(root=tmp_path, notify=False, sleep=lambda s: None)
    assert "blocked" in d._claim(a, "s-1", {})
    assert a.id in d._claim_skip and not d._halt and live.current() is None
    assert bl.read_back(a.id).status == "blocked"


def test_drain_stops_new_item_but_not_heal_round(live, mdb, tmp_path, monkeypatch):
    # Red if: a self-heal / account-switch round (reopened) is refused by drain as a new item → "stop after the current item" becomes stopping halfway
    bl = backlog(tmp_path, mdb)
    it = bl.add("in progress")
    monkeypatch.setattr(D.Dispatcher, "backlog", property(lambda self: bl))
    d = D.Dispatcher(root=tmp_path, notify=False, sleep=lambda s: None)
    d._fresh = it.id
    assert d._claim(it, "s-1", {}) == "" and d._fresh == ""
    d._release(it.id, "s-1", {"item": it.id, "result": "unverified"})
    bl.transition(it.id, "reopen", "self-heal redispatch")
    D.set_drain(True, D.RELOAD_NOTE)                              # autosync drain for code reload
    assert d._claim(it, "s-2", {}) == ""                          # next round of the same item proceeds
    d._release(it.id, "s-2", None)
    nxt = bl.add("next one")
    d._fresh = nxt.id
    assert "draining" in d._claim(nxt, "s-3", {}) and bl.read_back(nxt.id).status == "open"


def test_reads_rejected_by_db_are_state_down():
    # Red if: the DB refuses (permissions) while reading queue / drain / current item with a plain SqlError and the queue process exits with a traceback, no alert
    def rej(argv, **kw):
        return __import__("subprocess").CompletedProcess(argv, 3, "", "ERROR:  permission denied for table dispatch_queue")
    st = DS.Store(BD.Pg(["psql"], runner=rej), "gideon", "friday")
    for fn in (st.order, st.drain_note, st.current, st.holder, lambda: st.history(1), lambda: st.events(1)):
        with pytest.raises(DS.StateDown):
            fn()


def test_current_record_reads_db_for_codex_home_prune(live, mdb, tmp_path):
    # Red if: codex-home cleanup still reads current.json once in the DB (never written again) → deletes a live session's CODEX_HOME during handover
    bl = backlog(tmp_path, mdb)
    it = bl.add("codex running")
    uid, rev, row = start_row(bl, it.id)
    live.claim(it.id, "handoff", {}, expect="open", uid=uid, base_rev=rev, row=row)
    assert D.current_record()["session_id"] == "handoff"


def test_coord_order_conflict_leaves_auto_untouched(live, mdb, tmp_path, monkeypatch):
    # Red if: auto is set before writing the queue, so when a queue write conflict reports "not written" the item is already auto-dispatchable
    from gideon.coord import ops as CO
    bl = backlog(tmp_path, mdb)
    it = bl.add("to enqueue")

    def conflict(ids):
        raise D.OrderConflict("changed elsewhere")
    monkeypatch.setattr(D, "set_order", conflict)
    with pytest.raises(CO.CoordError):
        CO._queue_add_local(bl, [it.id])
    assert bl.read_back(it.id).auto is False


def test_alert_throttle_survives_flapping(monkeypatch):
    # Red if: the rate limit is cleared on every successful tick → a flapping DB pushes on every outage
    down, up = _down_store(), None
    cur = {"s": down}

    def ss(root=None, **kw):
        s = cur["s"]
        return s.active() and s if s is not None else None
    monkeypatch.setattr(D, "state_store", ss)
    monkeypatch.setattr(D, "ensure_state_imported", lambda root=None: None)
    pushes = []
    monkeypatch.setattr(D.R, "push_passive", lambda *a, **k: pushes.append(a) or 0)
    for s in (down, up, down, up, down):
        cur["s"] = s
        D.tick(1, spawn=lambda a: 1, d=_NoItems())
    assert len(pushes) == 1


class _NoItems:
    """Fake dispatcher for tick: nothing in the queue (only looks at tick's stop / alert logic)."""
    auth = None

    def next_item(self):
        return None

    @property
    def backlog(self):
        return type("BL", (), {"items": lambda self: []})()
