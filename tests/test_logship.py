# -*- coding: utf-8 -*-
"""logship: ship all logs / records to the Synology. rsync is always faked; never touches the real Synology.
The scheduled jobs logship-server / logship-mac must be mentioned per test_registry_coverage — this is where."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import logship as L

ROOT = Path(__file__).resolve().parents[1]
RECORDS = L.load_records(ROOT)


class FakeNas:
    """Fake rsync: mirrors the spool into a local directory and simulates the -n --checksum dry run (lists missing / different files)."""

    def __init__(self, dest: Path, up: bool = True):
        self.dest, self.up, self.calls = dest, up, []
        self.corrupt: set[str] = set()

    def __call__(self, args: list[str]):
        self.calls.append(args)
        if not self.up:
            return 255, "", "ssh: connect to host nas port 22: No route to host"
        if "--list-only" in args:
            return 0, "drwx . \n", ""
        srcs = [a for a in args if "/./" in a]
        if not srcs:                                    # single file (README)
            return 0, "", ""
        top, host = srcs[0].split("/./")
        src = Path(top)
        host = host.rstrip("/")
        dry = "-n" in args
        diff = []
        for f in sorted((src / host).rglob("*")):
            if f.is_dir() or f.name.endswith((".snap", ".tmp")):
                continue
            rel = f.relative_to(src / host)
            d = self.dest / host / rel
            same = d.exists() and d.read_bytes() == f.read_bytes() and str(rel) not in self.corrupt
            if not same:
                diff.append(f"{host}/{rel}")
                if not dry and str(rel) not in self.corrupt:
                    d.parent.mkdir(parents=True, exist_ok=True)
                    d.write_bytes(f.read_bytes())
        return 0, "".join(f">f++++++++ {r}\n" for r in diff) if dry else "", ""


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    home = tmp_path / "home"
    (home / "services").mkdir(parents=True)
    return tmp_path, home


def test_records_registry_valid_and_disjoint_from_service_ids():
    # Red: record without retention / wrong kind / id clashing with a service id → load_records raises ConfigError
    assert {r.kind for r in RECORDS} == {"record", "cache"}
    assert all(r.retention for r in RECORDS if r.kind == "record")
    assert any(r.id == "receipts-db" and r.kind == "record" for r in RECORDS)
    assert next(r for r in RECORDS if r.id == "agents-state").kind == "cache"       # contains credentials, never uploaded


def test_every_local_state_literal_in_source_is_registered():
    # Red: source code newly writes ~/.local/state/gideon/<new dir> or .rules-gate/<new file> without registering it in config/records.toml
    assert L.unregistered_in_source(ROOT, RECORDS) == []


def test_source_scan_catches_unregistered_state_name(tmp_path):
    # Red: the scanner can't see new literals → the lock above is toothless
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text('P = "~/.local/state/gideon/brand-new-dir/x.json"\n', encoding="utf-8")
    assert L.unregistered_in_source(tmp_path, RECORDS) == [".local/state/gideon/brand-new-dir"]


def test_unregistered_on_disk_flags_new_file(env):
    tmp, home = env
    st = L.state_root()
    (st / "ask").mkdir(parents=True)
    (st / "mystery.json").write_text("{}")
    bad = L.unregistered_on_disk(RECORDS, "server", ROOT, home)
    assert bad == [str(st / "mystery.json")]


def test_append_new_is_incremental_rotation_resets_and_month_buckets(env):
    tmp, home = env
    log = tmp / "a.log"
    spool = tmp / "spool"
    off: dict = {}
    log.write_text("one\n")
    assert L.append_new("svc", log, spool, off, 1_760_000_000) == 4
    assert L.append_new("svc", log, spool, off, 1_760_000_000) == 0          # nothing new → nothing duplicated
    with log.open("a") as f:
        f.write("two\n")
    assert L.append_new("svc", log, spool, off, 1_760_000_000) == 4
    month = L.month_of(1_760_000_000)
    assert (spool / "svc" / f"{month}.log").read_text() == "one\ntwo\n"
    log.write_text("x\n")                                                    # truncated → from the start
    assert L.append_new("svc", log, spool, off, 1_760_000_000) == 2
    assert (spool / "svc" / f"{month}.log").read_text() == "one\ntwo\nx\n"
    with log.open("a") as f:
        f.write("next\n")
    L.append_new("svc", log, spool, off, 1_765_000_000)                      # next month goes into a new file
    assert (spool / "svc" / f"{L.month_of(1_765_000_000)}.log").read_text() == "next\n"


def test_crash_between_spool_append_and_offset_save_does_not_duplicate(env):
    # Red: crash between "append spool" and "write watermark" appends the same chunk twice after restart
    tmp, home = env
    log, spool, off = tmp / "a.log", tmp / "spool", {}
    log.write_text("one\n")
    L.append_new("svc", log, spool, off, 1_760_000_000)
    saved = {k: dict(v, sizes=dict(v["sizes"])) for k, v in off.items()}     # watermark persisted at this moment
    with log.open("a") as f:
        f.write("two\n")
    L.append_new("svc", log, spool, off, 1_760_000_000)                      # appended, but the watermark wasn't saved
    off2 = saved                                                             # restart: old watermark read back
    L.append_new("svc", log, spool, off2, 1_760_000_000)
    assert (spool / "svc" / f"{L.month_of(1_760_000_000)}.log").read_text() == "one\ntwo\n"


def _setup_ship(tmp, home, monkeypatch, nas):
    log = home / "svc.log"
    log.write_text("hello\n")
    from gideon.dev import deploy as D
    sv = D.Service(id="demo-svc", title="t", owner="gideon-dev", host="server", kind="cron", log=str(log))
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    return log


def test_ship_nas_down_keeps_spool_then_recovers_without_loss_or_dup(env, monkeypatch):
    # Red: logs lost while the Synology is down / uploaded twice after recovery
    tmp, home = env
    nas = FakeNas(tmp / "nas", up=False)
    log = _setup_ship(tmp, home, monkeypatch, nas)
    now = 1_760_000_000
    r1 = L.ship(host="server", root=ROOT, home=home, run=nas, now=now)
    assert not r1.ok and "rsync transfer failed" in r1.error
    with log.open("a") as f:
        f.write("while-down\n")
    nas.up = True
    r2 = L.ship(host="server", root=ROOT, home=home, run=nas, now=now)
    assert r2.ok, r2.error
    got = (tmp / "nas" / "server" / "demo-svc" / f"{L.month_of(now)}.log").read_text()
    assert got == "hello\nwhile-down\n"
    L.ship(host="server", root=ROOT, home=home, run=nas, now=now)           # another round: no duplicates
    assert (tmp / "nas" / "server" / "demo-svc" / f"{L.month_of(now)}.log").read_text() == got


def test_ship_verify_mismatch_is_failure_and_blocks_prune(env, monkeypatch):
    # Red: transferred but verify mismatch still counts as success / local spool cleared
    tmp, home = env
    nas = FakeNas(tmp / "nas")
    _setup_ship(tmp, home, monkeypatch, nas)
    old = 1_750_000_000
    L.ship(host="server", root=ROOT, home=home, run=nas, now=old)
    nas.corrupt.add(f"demo-svc/{L.month_of(old)}.log")
    r = L.ship(host="server", root=ROOT, home=home, run=nas, now=1_770_000_000)
    assert not r.ok and r.unverified and not r.pruned
    assert (L.ship_dir() / "stage" / "server" / "demo-svc" / f"{L.month_of(old)}.log").exists()


def test_ship_prunes_only_verified_past_months(env, monkeypatch):
    # Red: current month's file cleared / cleared without verification
    tmp, home = env
    nas = FakeNas(tmp / "nas")
    log = _setup_ship(tmp, home, monkeypatch, nas)
    old, new = 1_750_000_000, 1_770_000_000
    L.ship(host="server", root=ROOT, home=home, run=nas, now=old)
    with log.open("a") as f:
        f.write("more\n")
    r = L.ship(host="server", root=ROOT, home=home, run=nas, now=new)
    spool = L.ship_dir() / "stage" / "server" / "demo-svc"
    assert r.ok and r.pruned == [f"demo-svc/{L.month_of(old)}.log"]
    assert not (spool / f"{L.month_of(old)}.log").exists() and (spool / f"{L.month_of(new)}.log").exists()
    assert (tmp / "nas" / "server" / "demo-svc" / f"{L.month_of(old)}.log").exists()    # Synology copy untouched


def test_record_files_only_kind_record_and_snapshot_sqlite(env, monkeypatch):
    # Red: cache uploaded / credentials uploaded / a live .db copied raw
    tmp, home = env
    st = L.state_root()
    (st / "ask").mkdir(parents=True)
    (st / "ask" / "a.md").write_text("q")
    (st / "agents").mkdir()
    (st / "agents" / "credentials.json").write_text("SECRET")
    con = sqlite3.connect(st / "gideon.db")
    con.execute("create table t(x)")
    con.execute("insert into t values (1)")
    con.commit()
    con.close()
    files = L.record_files(RECORDS, "server", ROOT, home)
    assert "ask-records" in files and "receipts-db" in files and "agents-state" not in files
    nas = FakeNas(tmp / "nas")
    monkeypatch.setattr("gideon.dev.deploy.load_services", lambda root=None: [])
    r = L.ship(host="server", root=ROOT, home=home, run=nas, now=1_760_000_000)
    assert r.ok, r.error
    assert (tmp / "nas" / "server" / "ask-records" / "a.md").read_text() == "q"
    snap = sqlite3.connect(tmp / "nas" / "server" / "receipts-db" / "gideon.db")
    assert snap.execute("select x from t").fetchone() == (1,)
    assert not list((tmp / "nas").rglob("credentials.json"))


def test_service_log_is_not_shipped_twice_as_a_record(env):
    # Red: one file is both a service log and matched by a record glob, stored twice on the Synology
    tmp, home = env
    st = L.state_root()
    (st / "dispatch").mkdir(parents=True)
    tick = st / "dispatch" / "tick.log"
    tick.write_text("x")
    files = L.record_files(RECORDS, "server", ROOT, home, {"dispatch-queue": tick})
    assert all(tick not in v for v in files.values())


def test_readme_and_find_locate_program(env):
    text = L.readme_text(ROOT)
    assert "logship-server" in text and "`dispatch-queue`" in text and "nasprune" in text
    rows = L.find("dispatch-queue", ROOT)
    assert rows and rows[0]["nas"] == "nas:logs/gideon/server/dispatch-queue/" and rows[0]["host"] == "server"
    assert L.find("no-such-program-xyz", ROOT) == []
    assert any(r["id"] == "receipts-db" for r in L.find("receipts", ROOT))


def test_every_service_log_with_host_is_covered_by_a_logship_service():
    # Red: a machine hosts services with logs but has no logship-<host> job (logs never get uploaded)
    from gideon.dev import deploy as D
    svs = D.load_services(ROOT)
    shippers = {s.host for s in svs if s.command == "bin/gideon-dev logs ship"}
    hosts = {s.host for s in svs if s.log and s.kind != "external"}
    assert hosts - shippers <= {"ubuntu4"}, f"these machines have service logs but no logship job: {hosts - shippers}"
    assert {"logship-server", "logship-mac"} <= {s.id for s in svs} and not {"logship-rusty", "logship-friday"} & {s.id for s in svs}   # friday has no clone


def test_cli_logs_find_and_check(env, capsys):
    from gideon.dev import cli
    assert cli.main(["logs", "find", "dispatch-queue"]) == 0
    assert "dispatch-queue" in capsys.readouterr().out
    assert cli.main(["logs", "find", "nope-nope"]) == 1
