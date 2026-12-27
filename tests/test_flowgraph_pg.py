# -*- coding: utf-8 -*-
"""LangGraph checkpoints in PG (bl-bcc5a1a1): thread_id spec, ⛔ secrets in state, run_thread resumes without replay,
resume from interrupt after killing the process, own schema + replayable migration, prune deletes done only.

The PG part uses the throwaway local PG from tests/pgtmp.py (unix socket only, ⛔ the real NAS); the real-NAS path only checks parameters, never connects.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TypedDict

import pytest

from gideon.adapters import flowgraph as FG
from gideon.adapters import graphpg as GP
from gideon.dev import backlogdb as BD
from gideon.dev import graphops as GO

ROOT = Path(__file__).resolve().parents[1]
LEAK = "abcd1234efgh"


# ---------------- thread_id spec ----------------

def test_thread_id_spec():
    # Red if: the thread_id spec changes (not <flow>:<business id>) or an id that would break the DB constraint is let through
    assert GP.thread_id("idle-publish", "idle-941539d0") == "idle-publish:idle-941539d0"
    assert FG.thread_config("idle-publish", "idle-941539d0") == {
        "configurable": {"thread_id": "idle-publish:idle-941539d0"}}
    for flow, biz in [("Idle", "x"), ("idle_publish", "x"), ("", "x"), ("idle", ""), ("idle", "a:b"),
                      ("idle", "a b"), ("idle", "-x"), ("idle", "x" * 129)]:
        with pytest.raises(GP.GraphPgError):
            GP.thread_id(flow, biz)
    with pytest.raises(FG.FlowError):
        FG.thread_config("idle", "a b")
    for flow, biz in [("idle-publish", "idle-941539d0\n"), ("idle-publish\n", "x")]:   # the trap where $ allows a trailing newline
        with pytest.raises(GP.GraphPgError):
            GP.thread_id(flow, biz)
    assert GP.split_thread("muse-approve:ask-8b914b93") == ("muse-approve", "ask-8b914b93")


def test_thread_id_regex_matches_migration_check():
    # Red if: the thread_id spec in code differs from the CHECK constraint of migration 0032 (code allows, DB rejects → registration fails after the run)
    sql = (BD.SQL_DIR / "0032_graph_checkpoint.sql").read_text("utf-8")
    assert GP.FLOW_RE.pattern.strip("^$") + ":" + GP.BIZ_RE.pattern.strip("^$") in sql


# ---------------- ⛔ secrets in state ----------------

@pytest.mark.parametrize("state", [
    {"api_token": LEAK},
    {"nested": [{"password": "hunter22xx"}]},
    {"note": "header Authorization: Bearer abcdefghijklmnop.qrs"},
    {"k": "sk-" + "a1" * 15},
    {"pem": "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nxx"},      # split: the whole string in the repo would trip test_no_secrets
    {"gh": "ghp_" + "A" * 36},
    {"jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"},
])
def test_secret_problem_hits_and_hides_value(state):
    # Red if: a secret / token shape in state goes unrecognized (ends up in the NAS checkpoint tables), or the problem text echoes the value
    why = GP.secret_problem(state)
    assert why
    assert not [v for v in json.dumps(state).split('"') if len(v) >= 10 and v in why]


@pytest.mark.parametrize("state", [
    {"secret_name": "icloud-caldav.pw", "token_count": 3, "tokens_used": 1200, "password_path": "~/.pgpass"},
    {"item": "idle-941539d0", "price": "C$9", "answer": "do", "token": ""},
    {"text": "这个 token 过期了,请重新登录"},      # Chinese by design: ordinary chat text
    {"rid": "a" * 64},
])
def test_secret_problem_allows_names_and_plain_text(state):
    # Red if: secret names / paths, counts, ordinary chat text or long hashes are misjudged as secrets (normal flows refused)
    assert GP.secret_problem(state) is None


class S(TypedDict, total=False):
    item: str
    prepared: bool
    answer: str
    applied: str
    api_token: str


def _counted_app(saver, log: list, *, fail_apply: bool = False, leak: bool = False):
    """prepare (side effect) → await decision → apply (side effect); log counts side effects (a replay adds one)."""
    def prepare(s):
        log.append("prepare")
        return {"prepared": True, **({"api_token": LEAK} if leak else {})}

    def ask(s):
        return {"answer": FG.interrupt({"question": f"{s['item']} go ahead?"})}

    def apply(s):
        log.append("apply")
        if fail_apply:
            raise RuntimeError("process died during apply")
        return {"applied": s["answer"]}
    return FG.build(S, {"prepare": prepare, "ask": ask, "apply": apply}, entry="prepare",
                    edges=[("prepare", "ask"), ("ask", "apply"), ("apply", FG.END)], checkpointer=saver)


@dataclasses.dataclass
class _Obj:
    note: str


class _Plain:
    def __init__(self):
        self.auth_header = "Bearer abcdefghijklmnop"


def test_secret_key_applies_to_nested_values():
    # Red if: a secret-looking key whose value is wrapped in a list / dict ({"password": ["x"]}) is missed
    assert "password" in GP.secret_problem({"password": ["hunter2x"]})
    assert "api_key" in GP.secret_problem({"cfg": {"api_key": {"value": "plainvalue"}}})
    assert GP.secret_problem({"secret_name": {"file": "icloud-caldav.pw"}, "token_count": 3}) is None
    shared = {"v": "plainvalue"}                         # same object first under a plain key, then under a secret key
    assert "api_key" in GP.secret_problem({"a": shared, "api_key": shared})


def test_secret_problem_walks_bytes_dataclass_objects():
    # Red if: secrets in bytes / dataclass / plain objects are missed (still written to the checkpoint)
    assert GP.secret_problem({"raw": b"x sk-" + b"a1" * 15})
    assert GP.secret_problem({"o": _Obj(note="Bearer abcdefghijklmnop")})
    assert GP.secret_problem([_Plain()])
    assert GP.secret_problem({"o": _Obj(note="plain note")}) is None


class _Model:
    """Like pydantic: model_dump() gives a new temporary dict each time (freed afterwards, the address gets reused)."""
    def __init__(self, note):
        self._note = note

    def model_dump(self):
        return {"inner": {"note": self._note}}


def test_secret_walk_temp_dumps_not_mistaken_as_seen():
    # Red if: "seen" is tracked by id without holding a reference: the address of the first object's temporary dump is reused and the second object's secret is missed
    for _ in range(20):
        assert GP.secret_problem([_Model("plain"), _Model("Bearer abcdefghijklmnop")])


def test_secret_walk_cycles_and_too_deep():
    # Red if: mutually referencing objects make the check loop / blow up, or a very deeply nested secret slips through
    a, b = _Plain(), _Plain()
    a.auth_header = b.auth_header = ""
    a.peer, b.peer = b, a
    shared = {"x": 1}
    a.kids = [shared] * 200
    assert GP.secret_problem({"a": a}) is None
    deep: dict = {"api_key": "zzzzzzzzzzzz"}
    for _ in range(GP.MAX_DEPTH + 5):
        deep = {"n": deep}
    assert "nested deeper" in GP.secret_problem(deep)


def test_secret_in_state_refused_before_checkpoint():
    # Red if: a node writes a token into state and it is still checkpointed (checkpoints go to the NAS = the secret leaves this machine)
    cp = FG.memory_checkpointer()
    with pytest.raises(FG.FlowError, match="no secrets"):
        FG.run_thread(_counted_app(cp, [], leak=True), "demo", "x1", {"item": "x1"})
    assert LEAK not in repr(cp.storage) + repr(cp.writes) + repr(cp.blobs)
    assert cp.threads["demo:x1"]["status"] == "running"     # stuck at the unwritten step, ⛔ recorded done
    with pytest.raises(FG.FlowError, match="no secrets"):           # secret already in the initial state: no checkpoint written → not registered
        FG.run_thread(_counted_app(cp, []), "demo", "x9", {"item": "x9", "api_token": LEAK})
    assert "demo:x9" not in cp.threads and LEAK not in repr(cp.storage) + repr(cp.writes) + repr(cp.blobs)


# ---------------- run_thread: resume the same thread, no replay ----------------

def test_run_thread_interrupt_dedup_resume_done():
    # Red if: a repeat trigger reruns a waiting / finished thread (side effects replayed), or resume doesn't continue from the interrupt
    cp, log = FG.memory_checkpointer(), []
    app = _counted_app(cp, log)
    r = FG.run_thread(app, "demo", "x1", {"item": "x1"})
    assert (r.status, r.ran, r.interrupts) == ("interrupted", True, [{"question": "x1 go ahead?"}])
    again = FG.run_thread(app, "demo", "x1", {"item": "x1"})
    assert (again.status, again.ran, log) == ("interrupted", False, ["prepare"])
    done = FG.run_thread(app, "demo", "x1", resume="do")
    assert (done.status, done.values["applied"], log) == ("done", "do", ["prepare", "apply"])
    dup = FG.run_thread(app, "demo", "x1", {"item": "x1"})
    assert (dup.status, dup.ran, log) == ("done", False, ["prepare", "apply"])
    assert cp.threads["demo:x1"]["status"] == "done"


def _noop(s):
    return {}


def test_resume_refused_when_not_waiting_and_fresh_needs_state():
    # Red if: resume is allowed on a thread not awaiting a decision (starts a new flow from scratch), a new thread runs without initial state, or a graph without checkpoints is accepted
    cp = FG.memory_checkpointer()
    app = _counted_app(cp, [])
    with pytest.raises(FG.FlowError, match="interrupt"):
        FG.run_thread(app, "demo", "x2", resume="do")
    with pytest.raises(FG.FlowError, match="initial state"):
        FG.run_thread(app, "demo", "x2")
    with pytest.raises(FG.FlowError, match="run_thread"):
        FG.run_thread(FG.build(S, {"n": _noop}, entry="n", edges=[("n", FG.END)]), "demo", "x3", {})


def test_crash_mid_run_continues_from_failed_node():
    # Red if: after a partial run (node raised / process gone) a trigger reruns from the start (side effects before the interrupt replayed), or it counts as done
    cp, log = FG.memory_checkpointer(), []
    FG.run_thread(_counted_app(cp, log), "demo", "x4", {"item": "x4"})
    with pytest.raises(RuntimeError):
        FG.run_thread(_counted_app(cp, log, fail_apply=True), "demo", "x4", resume="do")
    assert cp.threads["demo:x4"]["status"] == "running"
    r = FG.run_thread(_counted_app(cp, log), "demo", "x4", {"item": "ignored"})
    assert (r.status, r.ran, r.values["applied"]) == ("done", True, "do")
    assert log == ["prepare", "apply", "apply"]          # only the failed node re-entered, prepare not replayed


def test_repeat_trigger_corrects_stale_status_keeps_checkpoint_id():
    # Red if: the last run finished but wasn't recorded (still running) and a repeat trigger doesn't correct it → never pruned;
    # or the correction also moves checkpoint_id to the latest (a bypass-written checkpoint gets laundered)
    cp = FG.memory_checkpointer()
    app = _counted_app(cp, [])
    FG.run_thread(app, "demo", "s1", {"item": "s1"})
    FG.run_thread(app, "demo", "s1", resume="do")
    cp.threads["demo:s1"].update(status="running", done_at=None, checkpoint_id="0-old")
    r = FG.run_thread(app, "demo", "s1", {"item": "s1"})
    assert (r.status, r.ran) == ("done", False)
    t = cp.threads["demo:s1"]
    assert (t["status"], t["checkpoint_id"]) != ("done", "0-old") and t["status"] == "done" and t["done_at"]
    assert cp.prunable(-1) == ["demo:s1"]                  # corrected to done from never-done: id filled with the latest, prunable
    cp.threads["demo:s1"]["checkpoint_id"] = "0-old"      # already done: a repeat trigger ⛔ changes the id (no laundering)
    FG.run_thread(app, "demo", "s1", {"item": "s1"})
    assert cp.threads["demo:s1"]["checkpoint_id"] == "0-old" and cp.prunable(-1) == []


def test_registered_but_checkpoints_gone_refused():
    # Red if: still registered running / interrupted but checkpoints deleted by other than prune, and a trigger silently reruns (side effects replayed)
    cp, log = FG.memory_checkpointer(), []
    app = _counted_app(cp, log)
    FG.run_thread(app, "demo", "g1", {"item": "g1"})
    cp.delete_thread("demo:g1")
    with pytest.raises(FG.FlowError, match="checkpoints are gone"):
        FG.run_thread(app, "demo", "g1", {"item": "g1"})
    assert log == ["prepare"]


def test_pruned_then_bypass_run_not_deleted():
    # Red if: after the tombstone someone runs it bypassing run_thread, a repeat trigger sets it back to done and "launders" the new checkpoint, the next prune deletes it
    cp = FG.memory_checkpointer()
    app = _counted_app(cp, [])
    FG.run_thread(app, "demo", "pb", {"item": "pb"})
    FG.run_thread(app, "demo", "pb", resume="do")
    cp.threads["demo:pb"]["done_at"] -= 30 * 86400
    assert FG.prune_done(cp, 14, execute=True)["deleted"] == ["demo:pb"]
    cfg = FG.thread_config("demo", "pb")
    app.invoke({"item": "pb"}, cfg)
    app.invoke(FG.Command(resume="again"), cfg)                 # finished bypassing run_thread
    FG.run_thread(app, "demo", "pb", {"item": "pb"})              # repeat trigger
    cp.threads["demo:pb"]["done_at"] = (cp.threads["demo:pb"]["done_at"] or time.time()) - 30 * 86400
    assert cp.prunable(14) == []


def test_prune_one_failure_does_not_stop_the_rest():
    # Red if: a DB error on one delete aborts the round (the rest neither deleted nor recorded), or the error isn't in the result (the cron wrapper treats rc 0 as fine)
    cp = FG.memory_checkpointer()
    app = _counted_app(cp, [])
    for biz in ("e1", "e2"):
        FG.run_thread(app, "demo", biz, {"item": biz})
        FG.run_thread(app, "demo", biz, resume="do")
        cp.threads[f"demo:{biz}"]["done_at"] -= 30 * 86400
    real = cp.delete_thread

    def flaky(tid):
        if tid == "demo:e1":
            raise RuntimeError("db dropped")
        return real(tid)
    cp.delete_thread = flaky
    out = FG.prune_done(cp, 14, execute=True)
    assert out["deleted"] == ["demo:e2"] and "db dropped" in out["errors"]["demo:e1"]
    FG.run_thread(app, "demo", "e3", {"item": "e3"})       # lock found lost after deleting: still record the result + error
    FG.run_thread(app, "demo", "e3", resume="do")
    cp.threads["demo:e3"]["done_at"] -= 30 * 86400
    real_lock = cp.thread_lock

    @contextlib.contextmanager
    def lost(tid):
        with real_lock(tid):
            yield
        raise FG.FlowError(f"{tid} lost its thread lock midway")
    cp.thread_lock = lost
    out = FG.prune_done(cp, 14, execute=True)
    assert out["deleted"] == ["demo:e3"] and "lost its thread lock midway" in out["errors"]["demo:e3"]
    assert "errors" in GO.summarize_prune({"days": 14, **out, "execute": True})


def test_thread_lock_one_runner_at_a_time():
    # Red if: one thread can be run by two callers at once (each pushes once)
    cp = FG.memory_checkpointer()
    with cp.thread_lock("demo:x5"):
        with pytest.raises(FG.FlowError, match="is running elsewhere"):
            with cp.thread_lock("demo:x5"):
                pass
    with cp.thread_lock("demo:x5"):
        pass


def test_memory_prune_only_done_and_untouched():
    # Red if: prune deletes waiting / unfinished threads, or ones with a new checkpoint after being registered done
    cp = FG.memory_checkpointer()
    app = _counted_app(cp, [])
    for biz in ("done1", "done2"):
        FG.run_thread(app, "demo", biz, {"item": biz})
        FG.run_thread(app, "demo", biz, resume="do")
    FG.run_thread(app, "demo", "wait1", {"item": "b"})
    app.update_state(FG.thread_config("demo", "done2"), {"answer": "changed"})     # another checkpoint written bypassing run_thread
    for t in cp.threads.values():
        if t["done_at"]:
            t["done_at"] -= 30 * 86400
    FG.run_thread(app, "demo", "done2", {"item": "c"})      # repeat trigger (graph not run) ⛔ launders the bypass-written checkpoint
    assert FG.prune_done(cp, 14) == {"candidates": ["demo:done1"], "deleted": [], "left": {}, "busy": [], "changed": [], "errors": {}}
    out = FG.prune_done(cp, 14, execute=True)
    assert out["deleted"] == ["demo:done1"] and cp.threads["demo:done1"]["status"] == "pruned"
    assert FG.run_thread(app, "demo", "wait1", {"item": "b"}).status == "interrupted"
    log: list = []
    again = FG.run_thread(_counted_app(cp, log), "demo", "done1", {"item": "a"})   # checkpoints pruned, same business id triggered again
    assert (again.status, again.ran, log) == ("done", False, [])
    with pytest.raises(FG.FlowError, match="≥1"):
        FG.prune_done(cp, 0, execute=True)


def test_memory_checkpointer_not_used_in_production_code():
    # Red if: business / service code uses the in-process checkpointer (interrupts lost on pm2 restart / code swap) or creates tables at runtime; production always uses pg_checkpointer
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "src/*.py", "services/*.py"], capture_output=True,
                           text=True, check=True).stdout.split()
    # conftest.py is pytest fixtures (loaded only in tests, like test_*), not business code
    bad = [f for f in files if not Path(f).name.startswith("test_") and Path(f).name != "conftest.py"
           and f != "src/gideon/adapters/flowgraph.py"
           and any(k in (ROOT / f).read_text("utf-8", errors="replace")
                   for k in ("memory_checkpointer(", "pg_official_setup("))]
    assert bad == []


# ---------------- connection parameters (⛔ no real NAS connection) ----------------

def _root_with(tmp_path: Path, graph: str = "") -> Path:
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "backlog.toml").write_text(
        'store = "db"\n[db]\nhost = "10.0.1.5"\nport = 5433\ndbname = "gideon"\nuser = "gideon_admin"\n'
        f'{graph}\n[transport]\nserver = "local:/usr/bin/psql"\nmac = "ssh:server-remote"\n', "utf-8")
    return tmp_path


def test_conn_kwargs_from_backlog_toml_no_password(tmp_path, monkeypatch):
    # Red if: connection parameters don't come from config/backlog.toml / include a password / search_path isn't pinned to the own schema
    monkeypatch.setenv("GIDEON_BACKLOG_STORE", "db")
    gc = GP.load(_root_with(tmp_path))
    kw = GP.conn_kwargs(gc, "server", app="gideon-graph:demo")
    assert kw == {"host": "10.0.1.5", "port": 5433, "dbname": "gideon", "user": "gideon_admin",
                  "connect_timeout": GP.CONNECT_TIMEOUT, "application_name": "gideon-graph:demo",
                  "options": "-c search_path=gideon_graph"}
    assert not any("pass" in k for k in kw)
    assert gc.keep_done_days == 14


def test_conn_refused_on_ssh_transport_and_bad_config(tmp_path, monkeypatch):
    # Red if: mac (a machine using ssh) connects to PG directly, unregistered hosts are guessed, a bad [graph] isn't reported, or file mode still connects
    monkeypatch.setenv("GIDEON_BACKLOG_STORE", "db")
    gc = GP.load(_root_with(tmp_path))
    for host in ("mac", "nowhere"):
        with pytest.raises(GP.GraphPgError, match="can't reach the NAS PG"):
            GP.conn_kwargs(gc, host)
    with pytest.raises(FG.FlowError, match="can't reach the NAS PG"):
        with FG.pg_checkpointer("demo", root=tmp_path, host="mac"):
            pass
    for bad in ('[graph]\nschema = "Bad-Name"', "[graph]\nkeep_done_days = 0"):
        with pytest.raises(GP.GraphPgError):
            GP.load(_root_with(tmp_path, bad))
    monkeypatch.setenv("GIDEON_BACKLOG_STORE", "file")
    with pytest.raises(GP.GraphPgError, match="memory_checkpointer"):
        GP.load(tmp_path)


def test_real_config_graph_schema_matches_migration():
    # Red if: the schema in config differs from the one the migration creates (registry table not found / setup builds elsewhere)
    import tomllib
    g = tomllib.loads((ROOT / "config" / "backlog.toml").read_text("utf-8"))["graph"]
    assert f"CREATE SCHEMA IF NOT EXISTS {g['schema']};" in (BD.SQL_DIR / "0032_graph_checkpoint.sql").read_text("utf-8")


# ---------------- throwaway local PG ----------------

@pytest.fixture
def sockdb(pgdb):
    """New (unmigrated) DB; the throwaway PG must be started by local binaries (unix socket). psycopg can't reach docker mode → the only skip (psql-path tests still run)."""
    c, name = pgdb
    if c.bin is None:
        pytest.skip("throwaway PG is in docker, psycopg can't reach the unix socket")
    return c, name


@pytest.fixture
def gdb(sockdb):
    """A migrated new DB + psycopg parameters for it (unix socket)."""
    c, name = sockdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == [] and "0032_graph_checkpoint.sql" in pending
    kw = {"host": c.dir, "dbname": name, "user": "gideon_admin", "connect_timeout": 5,
          "application_name": "gideon-graph:test", "options": "-c search_path=gideon_graph"}
    return c, name, kw


_SHAPE = ("SELECT table_name, column_name, data_type, is_nullable, coalesce(column_default, '') "
          "FROM information_schema.columns WHERE table_schema = '{s}' AND table_name LIKE 'checkpoint%' "
          "UNION ALL SELECT tablename, indexname, regexp_replace(indexdef, ' ON {s}\\.', ' ON '), '', '' "
          "FROM pg_indexes WHERE schemaname = '{s}' AND tablename LIKE 'checkpoint%' ORDER BY 1, 2;")


def test_migration_schema_equals_langgraph_setup(gdb):
    # Red if: the tables / columns / keys / indexes / version numbers copied into migration 0032 differ from what langgraph PostgresSaver.setup() builds
    # (langgraph-checkpoint-postgres upgraded without a new migration: column clashes at runtime / version check passes)
    c, name, kw = gdb
    c.sql("gideon_admin", name, "CREATE SCHEMA lgref;")
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(**{**kw, "options": "-c search_path=lgref"}, autocommit=True, row_factory=dict_row) as conn:
        FG.pg_official_setup(conn)
    ours = c.sql("gideon_admin", name, _SHAPE.format(s="gideon_graph"))
    ref = c.sql("gideon_admin", name, _SHAPE.format(s="lgref"))
    assert ours == ref and "checkpoint_writes|task_path" in ours
    vers = "SELECT string_agg(v::text, ',' ORDER BY v) FROM {s}.checkpoint_migrations;"
    assert c.sql("gideon_admin", name, vers.format(s="gideon_graph")) == c.sql("gideon_admin", name, vers.format(s="lgref"))


def test_open_pg_refuses_old_checkpoint_schema_version(gdb):
    # Red if: the DB checkpoint table version is behind the installed langgraph-checkpoint-postgres yet used anyway (missing columns, fails mid-write)
    c, name, kw = gdb
    c.sql("gideon_admin", name, "DELETE FROM gideon_graph.checkpoint_migrations WHERE v = 9;")
    with pytest.raises(FG.FlowError, match="version 8"):
        with FG.open_pg(kw, "gideon_graph"):
            pass


def test_migration_replayable_and_tables_in_own_schema(gdb):
    # Red if: migration replay isn't idempotent / langgraph tables land in public or gideon / gideon_rw can't read-write / runtime still creates tables
    c, name, kw = gdb
    assert BD.migrate(c.pg("gideon_admin", name), execute=True) == ([], [])
    with FG.open_pg({**kw, "user": "gideon_rw"}, "gideon_graph") as cp:      # gideon_rw works without create-table rights
        r = FG.run_thread(_counted_app(cp, []), "demo", "rw1", {"item": "rw1"})
        assert r.status == "interrupted"
    with pytest.raises(BD.SqlError, match="permission denied"):              # the runtime account can't modify the version table
        c.sql("gideon_rw", name, "DELETE FROM gideon_graph.checkpoint_migrations;")
    got = c.sql("gideon_admin", name, "SELECT string_agg(table_schema || '.' || table_name, ',' ORDER BY table_name) "
                "FROM information_schema.tables WHERE table_name LIKE 'checkpoint%' OR table_name = 'thread';")
    assert got == ("gideon_graph.checkpoint_blobs,gideon_graph.checkpoint_migrations,gideon_graph.checkpoint_writes,"
                   "gideon_graph.checkpoints,gideon_graph.thread")
    assert c.sql("gideon_admin", name, "SELECT count(*) FROM gideon_graph.checkpoint_migrations;") == "10"
    assert c.sql("gideon_admin", name, "SELECT count(*) FROM gideon.schema_migrations "
                 "WHERE name = '0032_graph_checkpoint.sql';") == "1"


def test_open_pg_refuses_without_migration(sockdb):
    # Red if: used without migration 0032 (setup creates tables in another schema / registration fails only at runtime)
    c, name = sockdb
    kw = {"host": c.dir, "dbname": name, "user": "gideon_admin", "options": "-c search_path=gideon_graph"}
    with pytest.raises(FG.FlowError, match="migrate"):
        with FG.open_pg(kw, "gideon_graph"):
            pass


def test_open_pg_unreachable_is_flow_error(tmp_path):
    # Red if: an unreachable DB hangs / raises raw psycopg errors (callers can't handle), or silently falls back to memory checkpoints
    kw = {"host": str(tmp_path / "nosock"), "dbname": "x", "user": "gideon_admin", "connect_timeout": 1}
    t = time.time()
    with pytest.raises(FG.FlowError, match="cannot connect"):
        with FG.open_pg(kw, "gideon_graph"):
            pass
    assert time.time() - t < 15


def test_pg_run_thread_registry_and_secret_guard(gdb):
    # Red if: with PG checkpoints a repeat trigger reruns side effects, registry status is wrong, or a secret reaches the tables
    c, name, kw = gdb
    log: list = []
    with FG.open_pg(kw, "gideon_graph") as cp:
        app = _counted_app(cp, log)
        assert FG.run_thread(app, "demo", "p1", {"item": "p1"}).status == "interrupted"
        assert FG.run_thread(app, "demo", "p1", {"item": "p1"}).ran is False
        assert cp.readback("demo:p1")["thread"]["status"] == "interrupted"
        assert FG.run_thread(app, "demo", "p1", resume="do").status == "done"
        rb = cp.readback("demo:p1")
        assert rb["thread"]["status"] == "done" and rb["thread"]["done"] and rb["checkpoints"] >= 3
        assert log == ["prepare", "apply"]
        with pytest.raises(FG.FlowError, match="no secrets"):
            FG.run_thread(_counted_app(cp, [], leak=True), "demo", "p2", {"item": "p2"})
    dump = c.sql("gideon_admin", name,
                 "SELECT coalesce((SELECT string_agg(checkpoint::text, '') FROM gideon_graph.checkpoints), '') || "
                 "coalesce((SELECT string_agg(encode(blob, 'escape'), '') FROM gideon_graph.checkpoint_writes), '') || "
                 "coalesce((SELECT string_agg(encode(blob, 'escape'), '') FROM gideon_graph.checkpoint_blobs), '');")
    assert "p1" in dump and LEAK not in dump


def test_pg_thread_lock_across_connections(gdb):
    # Red if: two processes (two pools) can run the same thread at once
    _, _, kw = gdb
    with FG.open_pg(kw, "gideon_graph") as a, FG.open_pg(kw, "gideon_graph") as b:
        with a.thread_lock("demo:l1"):
            with pytest.raises(FG.FlowError, match="is running elsewhere"):
                with b.thread_lock("demo:l1"):
                    pass
        with b.thread_lock("demo:l1"):
            pass
        with contextlib.ExitStack() as st:              # locks don't take pool slots: holding 6 (pool max 4) the registry still works
            for i in range(6):
                st.enter_context(a.thread_lock(f"demo:many{i}"))
            a.mark("demo:many0", "running", None)
            assert a.status("demo:many0") == "running"


def test_pg_thread_lock_lost_midway_is_reported(gdb):
    # Red if: the lock connection drops midway (network blip / PG restart) and it is ignored, letting another process run the same thread unnoticed
    c, name, kw = gdb
    with FG.open_pg(kw, "gideon_graph") as cp:
        with pytest.raises(FG.FlowError, match="lost its thread lock midway"):
            with cp.thread_lock("demo:lost1"):
                c.sql("postgres", name, "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' "
                      "AND objsubid = 2 AND pid <> pg_backend_pid();")
        with cp.thread_lock("demo:lost1"):          # the dropped lock is released, can be taken again
            pass


def test_pg_forget_counts_blobs_and_writes(gdb):
    # Red if: delete_thread only deletes checkpoints and records pruned even when blobs / writes fail to delete (leftovers never cleaned)
    c, name, kw = gdb
    with FG.open_pg(kw, "gideon_graph") as cp:
        app = _counted_app(cp, [])
        for biz, keep in (("fb", "checkpoint_blobs"), ("fw", "checkpoint_writes")):
            FG.run_thread(app, "demo", biz, {"item": biz})
            FG.run_thread(app, "demo", biz, resume="do")
            gone = {"checkpoints", "checkpoint_blobs", "checkpoint_writes"} - {keep}
            assert c.sql("gideon_admin", name, f"SELECT count(*) FROM gideon_graph.{keep} WHERE thread_id = 'demo:{biz}';") != "0"
            c.sql("gideon_admin", name, "".join(f"DELETE FROM gideon_graph.{t} WHERE thread_id = 'demo:{biz}';" for t in gone))
            assert cp.forget(f"demo:{biz}") > 0, keep
            assert cp.readback(f"demo:{biz}")["thread"]["status"] == "done"


def test_pg_prune_only_done_old_and_untouched(gdb):
    # Red if: prune deletes threads awaiting a decision / not old enough / with a newer checkpoint, or leaves registry rows / checkpoints behind
    c, name, kw = gdb
    with FG.open_pg(kw, "gideon_graph") as cp:
        app = _counted_app(cp, [])
        for biz in ("old", "fresh", "touched"):
            FG.run_thread(app, "demo", biz, {"item": biz})
            FG.run_thread(app, "demo", biz, resume="do")
        FG.run_thread(app, "demo", "waiting", {"item": "w"})
        app.update_state(FG.thread_config("demo", "touched"), {"answer": "changed"})
        FG.run_thread(app, "demo", "touched", {"item": "touched"})     # repeat trigger ⛔ launders the bypass-written checkpoint
        c.sql("gideon_admin", name, "UPDATE gideon_graph.thread SET done_at = now() - interval '30 days' "
              "WHERE thread_id IN ('demo:old', 'demo:touched');"
              "UPDATE gideon_graph.thread SET updated_at = now() - interval '30 days' WHERE thread_id = 'demo:waiting';")
        assert FG.prune_done(cp, 14) == {"candidates": ["demo:old"], "deleted": [], "left": {}, "busy": [], "changed": [], "errors": {}}
        out = FG.prune_done(cp, 14, execute=True)
        assert out["deleted"] == ["demo:old"]
        rb = cp.readback("demo:old")
        assert (rb["thread"]["status"], rb["checkpoints"]) == ("pruned", 0)
        assert cp.readback("demo:waiting")["thread"]["status"] == "interrupted"
        assert cp.counts() == {"running": 0, "interrupted": 1, "done": 2, "pruned": 1, "checkpoint_threads": 3}
        log: list = []
        again = FG.run_thread(_counted_app(cp, log), "demo", "old", {"item": "old"})
        assert (again.status, again.ran, log) == ("done", False, [])


CHILD = r"""
import json, sys, time
from pathlib import Path
from gideon.adapters import flowgraph as FG
from gideon.dev import graphops as GO
kw, counter = json.loads(sys.argv[1]), Path(sys.argv[2])
with FG.open_pg(kw, "gideon_graph") as cp:
    r = FG.run_thread(GO.selftest_app(cp, counter), GO.SELFTEST_FLOW, "k1", {"item": "k1"})
    print(json.dumps({"status": r.status, "ran": r.ran}), flush=True)
    print(GO.READY, flush=True)
    time.sleep(120)
"""


def test_killed_process_resumes_from_interrupt_without_replay(gdb, tmp_path):
    # Red if: after SIGKILL while awaiting a decision (pm2 restart / code swap) a new process can't resume, or redoes the side effect before the interrupt
    _, _, kw = gdb
    counter = tmp_path / "effects.log"
    env = {**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT}"}
    p = subprocess.Popen([sys.executable, "-c", CHILD, json.dumps(kw), str(counter)], cwd=ROOT, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    lines: list = []
    deadline = time.time() + 60
    while time.time() < deadline:
        ln = p.stdout.readline()
        if not ln or ln.strip() == GO.READY:
            break
        lines.append(ln)
    p.send_signal(signal.SIGKILL)
    p.wait(timeout=10)
    assert p.returncode == -signal.SIGKILL and lines, p.stderr.read()
    assert json.loads(lines[-1]) == {"status": "interrupted", "ran": True}
    with FG.open_pg(kw, "gideon_graph") as cp:
        app = GO.selftest_app(cp, counter)
        r = FG.run_thread(app, GO.SELFTEST_FLOW, "k1", resume="do")
        assert (r.status, r.values["applied"], r.ran) == ("done", "do", True)
        assert FG.run_thread(app, GO.SELFTEST_FLOW, "k1", {"item": "k1"}).ran is False
        assert cp.readback(f"{GO.SELFTEST_FLOW}:k1")["thread"]["status"] == "done"
    assert counter.read_text("utf-8").splitlines() == ["prepare k1", "apply k1 do"]


def test_selftest_judge():
    # Red if: the ok criterion of graph selftest passes "side effect replayed", "the killed step wasn't really killed" or "a repeat trigger ran again"
    good = {"steps": [{"status": "interrupted", "killed": True}, {"status": "done", "values": {"applied": "do"}},
                      {"status": "done", "ran": False}],
            "effects": ["prepare b", "apply b do"], "readback": {"thread": {"status": "done"}}}
    assert GO.judge(good, "b")
    assert not GO.judge({**good, "effects": ["prepare b", "prepare b", "apply b do"]}, "b")
    assert not GO.judge({**good, "steps": [{**good["steps"][0], "killed": False}, *good["steps"][1:]]}, "b")
    assert not GO.judge({**good, "steps": [*good["steps"][:2], {"status": "done", "ran": True}]}, "b")
    assert not GO.judge({**good, "readback": {"thread": None}}, "b")


def test_graph_prune_service_registered_and_parses():
    # Red if: scheduled graph-prune-server isn't registered on server / its arguments don't exist in the CLI (cron rc 2 daily, unseen)
    from gideon.dev import cli as DCLI
    from gideon.dev import deploy as D
    sv = next(s for s in D.load_services(ROOT) if s.id == "graph-prune-server")
    assert (sv.host, sv.kind, sv.owner) == ("server", "cron", "gideon-dev")
    assert sv.command == "bin/gideon-dev graph prune --execute"
    a = DCLI.build_parser().parse_args(sv.command.split()[1:])
    assert (a.cmd, a.verb, a.execute, a.days) == ("graph", "prune", True, None)


def test_prune_summary_and_rc_inputs():
    # Red if: the prune summary reports a dry run as deleted / omits not fully deleted or running threads
    rep = {"days": 14, "execute": False, "candidates": ["a:b"], "deleted": [], "left": {}, "busy": []}
    assert "would delete (dry run) 1" in GO.summarize_prune(rep)
    rep = {**rep, "execute": True, "deleted": [], "left": {"a:b": 2}, "busy": ["c:d"], "changed": []}
    line = GO.summarize_prune(rep)
    assert "deleted 0" in line and "not fully deleted" in line and "c:d" in line


CHILD_MID = r"""
import json, sys, time
from pathlib import Path
from typing import TypedDict
from gideon.adapters import flowgraph as FG
kw, counter = json.loads(sys.argv[1]), Path(sys.argv[2])


class St(TypedDict, total=False):
    item: str
    done: bool


def slow(s):
    with counter.open("a") as f:
        f.write("slow\n")
    print("IN-NODE", flush=True)
    time.sleep(120)
    return {"done": True}


def after(s):
    with counter.open("a") as f:
        f.write("after\n")
    return {}


with FG.open_pg(kw, "gideon_graph") as cp:
    app = FG.build(St, {"slow": slow, "after": after}, entry="slow", edges=[("slow", "after"), ("after", FG.END)],
                   checkpointer=cp)
    FG.run_thread(app, "demo", "mid1", {"item": "mid1"})
"""


def test_killed_mid_node_releases_lock_and_reenters_that_node(gdb, tmp_path):
    # Red if: SIGKILL mid-node leaves the thread lock held (a new process gets "is running elsewhere" forever), or resume doesn't re-enter the unfinished node;
    # or a killed first run (registered only after invoke returns) is missed by open_threads, so recovery can't find it (bl-5456ff64)
    _, _, kw = gdb
    counter = tmp_path / "effects.log"
    env = {**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT}"}
    p = subprocess.Popen([sys.executable, "-c", CHILD_MID, json.dumps(kw), str(counter)], cwd=ROOT, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    deadline = time.time() + 60
    while time.time() < deadline and p.stdout.readline().strip() != "IN-NODE":
        pass
    p.send_signal(signal.SIGKILL)
    p.wait(timeout=10)
    assert p.returncode == -signal.SIGKILL, p.stderr.read()

    class St(TypedDict, total=False):
        item: str
        done: bool

    def slow(s):
        with counter.open("a") as f:
            f.write("slow\n")
        return {"done": True}

    def after(s):
        with counter.open("a") as f:
            f.write("after\n")
        return {}
    with FG.open_pg(kw, "gideon_graph") as cp:
        app = FG.build(St, {"slow": slow, "after": after}, entry="slow", edges=[("slow", "after"), ("after", FG.END)],
                       checkpointer=cp)
        assert cp.readback("demo:mid1") == {"thread": None, "checkpoints": 2}     # checkpoints, not registered
        assert cp.open_threads("demo") == ["demo:mid1"] and cp.open_threads("dem") == []
        for tid in cp.open_threads("demo"):                                   # recovery scan: resume what it finds
            r = FG.run_thread(app, "demo", tid.split(":", 1)[1], {"item": "ignored"})  # lock released with the process, re-enter at slow
        assert (r.status, r.ran, r.values.get("item")) == ("done", True, "mid1")
        assert cp.open_threads("demo") == [] and cp.readback("demo:mid1")["thread"]["status"] == "done"
    assert counter.read_text("utf-8").splitlines() == ["slow", "slow", "after"]


def test_open_threads_lists_running_and_interrupted_of_one_flow(gdb):
    # Red if: finished / other-flow threads are listed (the caller would wake what it shouldn't), or ones at an interrupt / half-run are missed
    c, name, kw = gdb
    mem = FG.memory_checkpointer()
    with FG.open_pg(kw, "gideon_graph") as cp:
        for saver in (cp, mem):
            app = _counted_app(saver, [])
            FG.run_thread(app, "demo", "waiting", {"item": "w"})
            FG.run_thread(app, "demo", "finished", {"item": "f"})
            FG.run_thread(app, "demo", "finished", resume="do")
            FG.run_thread(app, "other", "waiting", {"item": "o"})
            saver.mark("demo:halfway", "running", None)
            assert saver.open_threads("demo") == ["demo:halfway", "demo:waiting"]
            app.invoke({"item": "o"}, FG.thread_config("demo", "orphan"), durability="sync")   # checkpoints, not registered
            with saver.thread_lock("demo:orphan"):                                            # lock held = first run in progress
                assert saver.open_threads("demo") == ["demo:halfway", "demo:waiting"]
            assert saver.open_threads("demo") == ["demo:halfway", "demo:orphan", "demo:waiting"]
