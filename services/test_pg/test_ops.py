# -*- coding: utf-8 -*-
"""Regression locks for services/test_pg/ops.py + compose / pg_hba / cleanup.sh.

Everything uses an injected fake runner / fake connection; no 1.4, no network (tests are sealed). Each comment says what change turns it red.
"""
from __future__ import annotations

import importlib.util
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

DIR = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("test_pg_ops", DIR / "ops.py")
ops = importlib.util.module_from_spec(_spec)
sys.modules["test_pg_ops"] = ops
_spec.loader.exec_module(ops)


class FakeRun:
    """Record every ssh call; return preset output by "command text contains this string"."""

    def __init__(self, replies: dict[str, tuple[int, str]] | None = None, default=(0, "")):
        self.calls: list[tuple[list[str], bytes | None]] = []
        self.replies = replies or {}
        self.default = default

    def __call__(self, argv, input=None, capture_output=True, timeout=None):
        self.calls.append((argv, input))
        text = " ".join(argv) + " " + (input.decode(errors="replace") if isinstance(input, bytes) else "")
        rc, out = next((v for k, v in self.replies.items() if k in text), self.default)
        return subprocess.CompletedProcess(argv, rc, out.encode(), b"boom" if rc else b"")


# ---------- hard requirements on the deployment files ----------

def test_compose_is_lan_only_memory_capped_and_autostart():
    # binding 0.0.0.0 / no hard memory limit / no autostart / watchtower not excluded / hba not mounted → red (acceptance: LAN only, memory cap, starts on boot).
    t = "\n".join(ln for ln in (DIR / "docker-compose.yml").read_text().splitlines() if not ln.lstrip().startswith("#"))
    assert '"10.0.1.4:5442:5432"' in t and "0.0.0.0" not in t
    assert re.search(r"^\s+mem_limit: 640m$", t, re.M) and re.search(r"^\s+memswap_limit: 640m$", t, re.M)
    assert ops.MEM_LIMIT_BYTES == 640 * 1024 * 1024
    assert "restart: unless-stopped" in t
    assert 'com.centurylinklabs.watchtower.enable: "false"' in t
    assert "hba_file=/etc/gideon/pg_hba.conf" in t and "./conf:/etc/gideon:ro" in t


def test_compose_does_not_touch_dev_harness_pglane():
    # container name / port / volume colliding with devharness-pglane (5440, devharness-pglane_pgdata) → red (⛔ touching the dev-harness container).
    body = "\n".join(ln for ln in (DIR / "docker-compose.yml").read_text().splitlines() if not ln.lstrip().startswith("#"))
    assert "container_name: gideon-testpg" in body and "name: gideon-testpg" in body
    assert "devharness" not in body and "5440" not in body and "5441" not in body


def test_no_password_literal_in_repo_files():
    # a password written into compose / hba / scripts → red (⛔ in the repo): env vars only as ${...} references; ALTER ROLE's password only from a runtime variable.
    for name in ("docker-compose.yml", "conf/pg_hba.conf", "bin/cleanup.sh", "ops.py"):
        text = (DIR / name).read_text()
        for m in re.finditer(r"POSTGRES_PASSWORD:\s*(\S+)", text):
            assert m.group(1).startswith("${"), (name, m.group(0))
    assert "PASSWORD '{scram_verifier(pw)}'" in (DIR / "ops.py").read_text()      # only the hash is sent, plaintext never enters SQL
    assert not re.search(r"PASSWORD '[A-Za-z0-9_-]{8,}'", (DIR / "ops.py").read_text())


def test_ops_reads_no_environment_knobs():
    # ops.py reading PGPASSFILE / inventing GIDEON_* env vars (the push gate requires new env keys in env_registry, and this tool needs no such knob) → red.
    assert "os.environ" not in (DIR / "ops.py").read_text() and "getenv" not in (DIR / "ops.py").read_text()
    assert ops.pgpass_path() == Path.home() / ".pgpass" and ops.target() == "alex@10.0.1.4"


def test_hba_blocks_superuser_and_public():
    # superuser reachable over TCP / any grant to all / not ending in reject all / friday, server not in the allowlist → red (⛔ public network, superuser).
    rules = [ln.split() for ln in (DIR / "conf" / "pg_hba.conf").read_text().splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    assert rules[0][:2] == ["local", "all"]
    assert rules[1] == ["host", "all", "postgres", "all", "reject"]
    assert rules[-1] == ["host", "all", "all", "all", "reject"]
    for r in rules[2:-1]:
        assert r[0] == "host" and r[3].startswith("10.0.1.") and r[4] == "scram-sha-256", r
        assert set(r[2].split(",")) == {"gideon_test", "pool_verify"}, r
    assert {"10.0.1.9/32", "10.0.1.6/32"} <= {r[3] for r in rules[2:-1]}   # friday / server


def test_roles_sql_is_not_superuser_and_connections_fit():
    # a role gaining SUPERUSER / CREATEROLE, or the two connection limits summing past the max_connections headroom → red.
    s = ops.ROLES_SQL
    assert "NOSUPERUSER" in s and "NOCREATEROLE" in s and "CREATEDB" in s
    assert not re.search(r"(?<!NO)SUPERUSER|(?<!NO)CREATEROLE|(?<!NO)REPLICATION|(?<!NO)BYPASSRLS", s)
    limits = [int(x) for x in re.findall(r"CONNECTION LIMIT (\d+)", s)]
    maxc = int(re.search(r"max_connections=(\d+)", (DIR / "docker-compose.yml").read_text()).group(1))
    assert len(limits) == 2 and sum(limits) <= maxc - 8
    assert "'gideon_test'" in s and "'pool_verify'" in s
    # a permission-switching role that can log in / is granted to others → red
    for r in ops.HELPER_ROLES:
        assert f"CREATE ROLE {r} NOLOGIN;" in s and f"ALTER ROLE {r} NOLOGIN NOSUPERUSER NOCREATEDB" in s
    assert re.findall(r"^GRANT (.+) TO (.+);$", s, re.M)[0] == (", ".join(ops.HELPER_ROLES), "gideon_test WITH INHERIT TRUE, SET TRUE")


def test_cleanup_script_scope_and_validation():
    # cleanup widened to other roles / age criterion lost / MAXH not validated (injection) → red.
    t = (DIR / "bin" / "cleanup.sh").read_text()
    # cleanup must cover every role name under which gideon_test can create a database
    assert "rolname IN ('gideon_test', 'pool_verify', 'gideon_admin', 'gideon_rw', 'gideon_ro')" in t
    assert all(f"'{r}'" in t for r in (*ops.ROLES, *ops.HELPER_ROLES))
    assert "pg_stat_file('base/' || d.oid || '/PG_VERSION')" in t and "WITH (FORCE)" in t
    assert subprocess.run(["sh", "-n", str(DIR / "bin" / "cleanup.sh")]).returncode == 0
    r = subprocess.run(["sh", str(DIR / "bin" / "cleanup.sh")], env={"MAXH": "1; drop", "PATH": os.environ["PATH"]},
                       capture_output=True, text=True)
    assert r.returncode == 2 and "whole number" in r.stderr


def test_cleanup_script_drops_every_listed_db_not_just_the_first(tmp_path):
    # docker exec -i inside the loop eats the loop's stdin → only the first database is dropped yet "N dropped" is reported → red.
    # fake docker: ps reports healthy; exec with -At = list databases (three DROPs); otherwise it drains stdin like real docker exec -i, then records the statement.
    log = tmp_path / "ran.log"
    fake = tmp_path / "docker"
    fake.write_text(
        '#!/bin/sh\n'
        'case "$1" in ps) echo abc123; exit 0;; esac\n'
        'cat >/dev/null 2>&1 || true\n'                       # simulate exec -i draining stdin
        'case " $* " in *" -At "*) printf "DROP DATABASE IF EXISTS a WITH (FORCE)\\nDROP DATABASE IF EXISTS b WITH (FORCE)\\n'
        'DROP DATABASE IF EXISTS c WITH (FORCE)\\n";; *) echo "$*" >> ' + str(log) + ';; esac\n')
    fake.chmod(0o755)
    r = subprocess.run(["sh", str(DIR / "bin" / "cleanup.sh")], env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "MAXH": "24"},
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    ran = log.read_text()
    assert all(f"DROP DATABASE IF EXISTS {n} WITH (FORCE)" in ran for n in "abc"), ran
    assert "cleanup ok: 3 leftover databases older than 24h" in r.stdout


# ---------- ~/.pgpass ----------

def test_merge_pgpass_replaces_only_that_role():
    # merging eats other lines (NAS, devharness-pglane's postgres) / two lines for one role → red.
    old = "10.0.1.5:5433:gideon:gideon_ro:x\n10.0.1.4:5440:*:postgres:p\n10.0.1.4:5442:*:gideon_test:old\n"
    new = ops.merge_pgpass(old, "gideon_test", "NEW")
    assert new.count("gideon_test") == 1 and "10.0.1.4:5442:*:gideon_test:NEW" in new
    assert "10.0.1.5:5433:gideon:gideon_ro:x" in new and "10.0.1.4:5440:*:postgres:p" in new
    assert ops.read_pgpass_password(new, "gideon_test") == "NEW" and ops.read_pgpass_password(new, "pool_verify") is None


def test_new_line_goes_first_so_wildcard_lines_cannot_shadow_it():
    # new line appended at the end → an earlier broad wildcard line matches first in libpq, the old password is still used after rotation → red.
    old = "*:*:*:*:wild\n10.0.1.4:5442:*:gideon_test:old\n"
    new = ops.merge_pgpass(old, "gideon_test", "NEW")
    assert new.splitlines()[0] == "10.0.1.4:5442:*:gideon_test:NEW" and new.splitlines()[1] == "*:*:*:*:wild"
    assert ops.merge_pgpass(new, "gideon_test", None) == "*:*:*:*:wild\n"


def test_write_pgpass_is_0600(tmp_path):
    # ~/.pgpass mode wider than 600 (libpq ignores it, and it leaks) → red.
    p = tmp_path / ".pgpass"
    ops.write_pgpass("gideon_test", "pw1", p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and "gideon_test:pw1" in p.read_text()
    ops.write_pgpass("pool_verify", "pw2", p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and p.read_text().count("\n") == 2


# ---------- the password travels only on stdin (and only as a hash) ----------

class LoginConn:
    """Fake connection for login_ok: records the password used to log in; ok=False simulates failure."""
    seen: list[str] = []

    def __init__(self, ok=True):
        self.ok = ok

    def __call__(self, **kw):
        if not self.ok:
            raise RuntimeError("password authentication failed")
        LoginConn.seen.append(kw["password"])
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql):
        class R:
            def fetchone(self):
                return (1,)
        return R()


def test_passwd_generates_and_sends_only_scram_hash(tmp_path, capsys):
    # plaintext password in ssh argv / stdin (SQL, logged by the server on error) / stdout → red; stdin may hold only the SCRAM hash;
    # and a real login with the local password was read back (no success without read-back).
    p = tmp_path / ".pgpass"
    run, conn = FakeRun(), LoginConn()
    LoginConn.seen = []
    assert ops.passwd("gideon_test", run=run, path=p, connect=conn) == 0
    pw = ops.read_pgpass_password(p.read_text(), "gideon_test")
    assert pw and len(pw) >= 30 and LoginConn.seen == [pw]
    argv, stdin = run.calls[-1]
    assert pw not in " ".join(argv) and pw not in stdin.decode()
    assert re.fullmatch(r"ALTER ROLE gideon_test PASSWORD 'SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+';",
                        stdin.decode().strip())
    out = capsys.readouterr()
    assert pw not in out.out and pw not in out.err


def test_scram_verifier_matches_postgres_format_and_is_salted():
    # hash algorithm / format changes (server rejects or does not recognize) → red; same password with different salts must differ; a given salt is deterministic.
    a = ops.scram_verifier("pencil", salt=b"0123456789abcdef")
    assert a == ops.scram_verifier("pencil", salt=b"0123456789abcdef") and a != ops.scram_verifier("pencil")
    assert a.startswith("SCRAM-SHA-256$4096:MDEyMzQ1Njc4OWFiY2RlZg==$") and a.count(":") == 2 and a.count("$") == 2
    # correctness of the algorithm itself is guarded by "real login read-back on 1.4" (login_ok at the end of passwd / ops.py selftest); here only format and salt.


def test_passwd_reuses_local_password_unless_rotate(tmp_path):
    # password changed without --rotate (other machines' ~/.pgpass stop working) / not changed with --rotate → red.
    p = tmp_path / ".pgpass"
    ops.passwd("pool_verify", run=FakeRun(), path=p, connect=LoginConn())
    first = ops.read_pgpass_password(p.read_text(), "pool_verify")
    ops.passwd("pool_verify", run=FakeRun(), path=p, connect=LoginConn())
    assert ops.read_pgpass_password(p.read_text(), "pool_verify") == first
    ops.passwd("pool_verify", rotate=True, run=FakeRun(), path=p, connect=LoginConn())
    assert ops.read_pgpass_password(p.read_text(), "pool_verify") != first


def test_passwd_failures_report_and_never_roll_back_local_password(tmp_path, capsys):
    # ALTER fails on 1.4 yet the local password is written / old password "rolled back" after failure (1.4 may have changed it when ssh dropped → a dead password restored) / success reported though read-back login fails
    # / error output carrying the password → red; every failure gives rc=1 and says to rerun --rotate.
    p = tmp_path / ".pgpass"
    assert ops.passwd("gideon_test", run=FakeRun(default=(1, "")), path=p, connect=LoginConn()) == 1
    assert not p.exists() or ops.read_pgpass_password(p.read_text(), "gideon_test") is None
    assert "--rotate" in capsys.readouterr().err
    ops.passwd("pool_verify", run=FakeRun(), path=p, connect=LoginConn())
    old = ops.read_pgpass_password(p.read_text(), "pool_verify")
    assert ops.passwd("pool_verify", rotate=True, run=FakeRun(default=(1, "")), path=p, connect=LoginConn()) == 1
    assert ops.read_pgpass_password(p.read_text(), "pool_verify") == old        # local untouched: 1.4 was not changed, the old password is still right
    assert ops.passwd("pool_verify", rotate=True, run=FakeRun(), path=p, connect=LoginConn(ok=False)) == 1
    assert "read-back failed" in capsys.readouterr().err
    new = ops.read_pgpass_password(p.read_text(), "pool_verify")
    assert new != old                                                            # 1.4 changed: keep the new password locally, no rollback


def test_passwd_redacts_password_in_remote_error(tmp_path, capsys):
    # a password in remote error output relayed to the terminal as is → red (backstop: even though only the hash is sent, never echo the password).
    class Echo(FakeRun):
        def __call__(self, argv, input=None, capture_output=True, timeout=None):
            return subprocess.CompletedProcess(argv, 1, b"", b"ERROR near: " + (input or b""))
    p = tmp_path / ".pgpass"
    assert ops.passwd("gideon_test", run=Echo(), path=p, connect=LoginConn()) == 1
    err = capsys.readouterr().err
    assert "SCRAM-SHA-256" in err                              # the echoed SQL holds only the hash
    assert not p.exists() or ops.read_pgpass_password(p.read_text(), "gideon_test") is None


def test_passwd_refuses_hand_edited_password_that_could_break_sql(tmp_path):
    # a password with a quote / space in ~/.pgpass reused as is → red (a reused password must be in this tool's format); require --rotate to regenerate.
    p = tmp_path / ".pgpass"
    p.write_text(ops.pgpass_prefix("gideon_test") + "ab'; DROP ROLE x; --\n")
    run = FakeRun()
    assert ops.passwd("gideon_test", run=run, path=p, connect=LoginConn()) == 1 and not run.calls
    assert ops.passwd("gideon_test", rotate=True, run=run, path=p, connect=LoginConn()) == 0
    assert ops.distribute("gideon_test", "server-remote", run=FakeRun(), path=tmp_path / "none") == 1


def test_write_pgpass_concurrent_roles_keep_every_line(tmp_path, monkeypatch):
    # unlocked read-modify-write / shared fixed temp file → two roles writing at once lose or truncate lines → red (a sleep in merge widens the race, without a lock lines are lost).
    import threading
    import time
    real = ops.merge_pgpass

    def slow(text, role, pw):
        out = real(text, role, pw)
        time.sleep(0.003)
        return out
    monkeypatch.setattr(ops, "merge_pgpass", slow)
    p = tmp_path / ".pgpass"
    p.write_text("10.0.1.5:5433:gideon:gideon_ro:keepme\n")
    ts = [threading.Thread(target=lambda r=r, i=i: ops.write_pgpass(r, f"pw{i}" + "x" * 20, p))
          for i in range(25) for r in ops.ROLES]
    [t.start() for t in ts]
    [t.join() for t in ts]
    text = p.read_text()
    assert "keepme" in text and all(ops.read_pgpass_password(text, r) for r in ops.ROLES)
    assert text.count("\n") == 3 and not [x for x in tmp_path.iterdir() if x.name.startswith(".pgpass.") and not x.name.endswith(".lock")]


def test_passwd_rejects_unknown_role(tmp_path):
    # able to set a password for any role (including postgres) → red.
    with pytest.raises(SystemExit):
        ops.passwd("postgres", run=FakeRun(), path=tmp_path / ".pgpass")


def test_distribute_sends_line_via_stdin_only(tmp_path):
    # password passed in argv / target ~/.pgpass overwritten whole (not merged) → red; no local line must be said, rc=1.
    p = tmp_path / ".pgpass"
    assert ops.distribute("gideon_test", "server-remote", run=FakeRun(), path=p) == 1
    ops.passwd("gideon_test", run=FakeRun(), path=p, connect=LoginConn())
    pw = ops.read_pgpass_password(p.read_text(), "gideon_test")
    run = FakeRun()
    assert ops.distribute("gideon_test", "server-remote", run=run, path=p) == 0
    argv, stdin = run.calls[0]
    assert "server-remote" in argv and pw not in " ".join(argv)
    assert stdin.decode() == f"10.0.1.4:5442:*:gideon_test:{pw}\n"
    script = argv[-1]
    assert script.startswith("set -eu") and "mv " in script            # any step failing fails the whole, no overwrite with a partial file
    assert "awk -v p=" in script and "index($0, p) != 1" in script and "grep" not in script   # literal line-start prefix filter, not substring
    assert "mkdir " in script and "rmdir " in script                   # concurrency lock on the target
    assert script.index('cat > "$t"') < script.index('>> "$t"')        # new line goes first
    assert ops.distribute("gideon_test", "server-remote", run=FakeRun(default=(255, "")), path=p) == 1


# ---------- cleanup / status / diff ----------

def test_cleanup_ships_repo_script_and_propagates_rc():
    # script not taken from the repo (depends on the copy on 1.4) / hours not passed / failing rc swallowed (cron records success) → red.
    run = FakeRun(default=(0, "cleanup ok: 2 leftover databases\n"))
    assert ops.cleanup(6, run=run) == 0
    argv, stdin = run.calls[0]
    assert "MAXH=6" in " ".join(argv) and stdin == (DIR / "bin" / "cleanup.sh").read_bytes()
    assert ops.cleanup(24, run=FakeRun(default=(1, ""))) == 1


MEM = 640 * 1024 * 1024
GOOD_INSPECT = f"running|healthy|{MEM}|{MEM}|unless-stopped|5432/tcp=10.0.1.4:5442,;"
GOOD_ROLES = "gideon_test|t|f|f|t|f|f|44\npool_verify|t|f|f|t|f|f|8\n"
GOOD_HELPERS = "".join(f"{r}|f|t|f|gideon_test|\n" for r in ("gideon_admin", "gideon_ro", "gideon_rw"))


def _status_run(inspect=GOOD_INSPECT, roles=GOOD_ROLES, helpers=GOOD_HELPERS):
    return FakeRun({"docker inspect": (0, inspect), "pg_has_role('gideon_test'": (0, helpers), "rolcanlogin": (0, roles), "pg_hba_file_rules": (0, "0\n"),
                    "docker stats": (0, "gideon-testpg 30MiB / 640MiB\nMem: 2898 700 100 1 2000 1800\n")},
                   default=(0, "0|0\n"))


def test_status_ok_and_each_hard_condition_fails():
    # memory / swap limit changed / port published on an extra NIC or 0.0.0.0 / container unhealthy / restart policy lost / role privilege drift / missing read-back yet rc=0 → red (patrol would miss it).
    assert ops.status(run=_status_run()) == 0
    bad_inspect = [GOOD_INSPECT.replace("healthy", "unhealthy"), GOOD_INSPECT.replace(f"|{MEM}|{MEM}|", f"|0|{MEM}|"),
                   GOOD_INSPECT.replace(f"|{MEM}|{MEM}|", f"|{MEM}|{MEM * 4}|"), GOOD_INSPECT.replace("unless-stopped", "no"),
                   GOOD_INSPECT.replace("10.0.1.4:5442,", "0.0.0.0:5442,"),
                   GOOD_INSPECT.replace("10.0.1.4:5442,", "10.0.1.4:5442,10.0.1.77:5442,"),
                   GOOD_INSPECT.replace("5432/tcp=10.0.1.4:5442", "9999/tcp=10.0.1.4:5442")]
    for ins in bad_inspect:
        assert ops.status(run=_status_run(inspect=ins)) == 1, ins
    for roles in ("gideon_test|t|t|f|t|f|f|44\npool_verify|t|f|f|t|f|f|8\n",       # superuser
                  "gideon_test|f|f|f|t|f|f|44\npool_verify|t|f|f|t|f|f|8\n",       # cannot log in
                  "gideon_test|t|f|f|t|t|f|44\npool_verify|t|f|f|t|f|f|8\n",       # replication
                  "gideon_test|t|f|f|t|f|t|44\npool_verify|t|f|f|t|f|f|8\n",       # bypass RLS
                  "gideon_test|t|f|f|t|f|f|-1\npool_verify|t|f|f|t|f|f|8\n",       # unlimited connections
                  "gideon_test|t|f|f|t|f|f|44\npool_verify|t|f\n",                   # truncated line
                  "gideon_test|t|f|f|t|f|f|44\n"):                                   # one role missing
        assert ops.status(run=_status_run(roles=roles)) == 1, roles
    for helpers in (GOOD_HELPERS.replace("gideon_rw|f|t|f|gideon_test|\n", ""),                       # one missing
                    GOOD_HELPERS.replace("gideon_admin|f", "gideon_admin|t"),                           # can log in / privileged
                    GOOD_HELPERS.replace("gideon_ro|f|t", "gideon_ro|f|f"),                             # inherit or SET lost
                    GOOD_HELPERS.replace("gideon_rw|f|t|f", "gideon_rw|f|t|t"),                          # pool_verify gets it indirectly
                    GOOD_HELPERS.replace("gideon_ro|f|t|f|gideon_test|", "gideon_ro|f|t|f|gideon_test,other|"),   # granted to others
                    GOOD_HELPERS.replace("gideon_ro|f|t|f|gideon_test|", "gideon_ro|f|t|f|gideon_test|pg_write_all_data"), ""):
        assert ops.status(run=_status_run(helpers=helpers)) == 1, helpers
    assert ops.status(run=FakeRun({"docker inspect": (1, "")})) == 1


def test_status_fails_when_probes_unreadable():
    # database count / memory probe unreadable yet treated as 0 / empty with rc=0 → red.
    r = _status_run()
    r.replies["FROM pg_database d JOIN"] = (1, "")
    assert ops.status(run=r) == 1
    r = _status_run()
    r.replies["docker stats"] = (1, "")
    assert ops.status(run=r) == 1


def _diff_run(content_of):
    def _r(argv, input=None, capture_output=True, timeout=None):
        c = content_of(argv[-1].split("services/gideon-testpg/")[1])
        return subprocess.CompletedProcess(argv, 0 if c is not None else 1, c or b"", b"")
    return _r


def test_diff_detects_drift_and_unreadable():
    # 1.4 run directory differing from the repo / unreadable yet reported same → red.
    assert ops.diff(run=_diff_run(lambda rel: (DIR / rel).read_bytes())) == 0
    assert ops.diff(run=_diff_run(lambda rel: b"x")) == 1
    assert ops.diff(run=_diff_run(lambda rel: None)) == 1


def test_up_pushes_files_then_creates_roles_and_reads_back():
    # up does not push files / create roles / read back (status) / unconditionally overwrites .env / runs down -v normally (wipes databases) → red.
    run = _status_run()
    assert ops.up(run=run) == 0
    texts = [" ".join(a) for a, _ in run.calls]
    assert any("tar -C services/gideon-testpg -xf -" in t and "conf" in t for t in texts)
    assert any("[ -f .env ]" in t for t in texts)            # an existing .env is left alone
    assert any("compose up -d --wait" in t for t in texts)
    assert any(s and b"ALTER ROLE gideon_test" in s and b"NOSUPERUSER" in s for _, s in run.calls)
    assert any(s and b"pg_reload_conf" in s for _, s in run.calls)           # allowlist changes must be reloaded by PG
    bad = _status_run()
    bad.replies["pg_hba_file_rules"] = (0, "2\n")           # syntax error in the rules file → up fails, no success report
    assert ops.up(run=bad) == 1
    assert not any("down -v" in t for t in texts)
    run2 = _status_run()
    ops.up(reset=True, run=run2)
    assert any("down -v" in " ".join(a) for a, _ in run2.calls)
    assert ops.up(run=FakeRun(default=(1, ""))) == 1


# ---------- selftest ----------

class FakeConn:
    def __init__(self, role, foreign_droppable=0, readback_fails=False, privileged=False):
        self.role, self.foreign_droppable, self.created = role, foreign_droppable, set()
        self.readback_fails, self.privileged, self.ran = readback_fails, privileged, []
        self.mine = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.ran.append(s)

        class R:
            def __init__(self, v):
                self.v = v

            def fetchone(self):
                return self.v
        if s.startswith("SELECT current_user"):
            return R((self.role, self.privileged))
        if s.startswith(("SET ROLE ", "RESET ROLE")):
            return R(None)
        if s.startswith("CREATE DATABASE"):
            self.created.add(s.split('"')[1])
            return R(None)
        if "count(*) FROM pg_database WHERE datname" in s:
            return R((0 if self.readback_fails else 1 if params[0] in self.created else 0,))
        if "pg_has_role(current_user" in s:
            self.mine = params[0]
            return R((self.foreign_droppable,))
        if s.startswith("DROP DATABASE IF EXISTS"):
            self.created.discard(s.split('"')[1])
            return R(None)
        raise AssertionError(s)       # any other statement (especially DROP of someone else's database) is a violation


def test_selftest_checks_ownership_read_only_and_always_cleans_up(capsys):
    # selftest really DROPs another role's database (a misconfigured role destroys someone's running database) / reports ok though it may drop others' databases / leaves a temp database after create read-back fails
    # / reports ok though the role has superuser / replication → red.
    c = FakeConn("gideon_test")
    assert ops.selftest("gideon_test", connect=lambda **kw: c) == 0
    assert not c.created and not any(x.startswith("DROP DATABASE") and "IF EXISTS" not in x for x in c.ran)
    own = next(x for x in c.ran if "pg_has_role(current_user" in x)       # the fake connection cannot evaluate SQL: assert the criterion is written right
    assert "pg_has_role(current_user, d.datdba, 'MEMBER')" in own and "d.datdba NOT IN (SELECT oid FROM pg_roles WHERE rolname = ANY(%s))" in own
    # "own" database owners: gideon_test includes the permission-switching roles for tests; pool_verify only itself
    assert c.mine == ["gideon_test", *ops.HELPER_ROLES]
    # the two steps fixtures really do must be self-tested: create a database for a given owner, switch to the three roles (grant lost but selftest still ok → red)
    assert any(x.startswith("CREATE DATABASE") and x.endswith("OWNER gideon_admin") for x in c.ran)
    assert [x for x in c.ran if x.startswith("SET ROLE ")] == [f"SET ROLE {r}" for r in ops.HELPER_ROLES]
    c3 = FakeConn("pool_verify")
    assert ops.selftest("pool_verify", connect=lambda **kw: c3) == 0 and c3.mine == ["pool_verify"]
    assert ops.selftest("gideon_test", connect=lambda **kw: FakeConn("gideon_test", foreign_droppable=2)) == 1
    c2 = FakeConn("pool_verify", readback_fails=True)
    assert ops.selftest("pool_verify", connect=lambda **kw: c2) == 1 and not c2.created        # temp database dropped even when read-back fails
    assert ops.selftest("gideon_test", connect=lambda **kw: FakeConn("gideon_test", privileged=True)) == 1
    assert "FAIL" in capsys.readouterr().out


def test_selftest_create_failure_does_not_drop_anything():
    # finally force-dropping the same-named database after CREATE DATABASE failed (name taken by others / another selftest) → red.
    class Boom(FakeConn):
        def execute(self, sql, params=None):
            if " ".join(sql.split()).startswith("CREATE DATABASE"):
                self.ran.append("CREATE")
                raise RuntimeError("already exists")
            return super().execute(sql, params)
    c = Boom("gideon_test")
    with pytest.raises(RuntimeError):
        ops.selftest("gideon_test", connect=lambda **kw: c)
    assert not any(x.startswith("DROP") for x in c.ran)


def test_main_usage_and_dispatch(monkeypatch):
    # unknown subcommand / missing argument treated as success → red.
    assert ops.main([]) == 2 and ops.main(["bogus"]) == 2 and ops.main(["passwd"]) == 2
    assert ops.main(["cleanup", "--hours", "x"]) == 2
    monkeypatch.setattr(ops, "cleanup", lambda hours=24, run=None: hours)
    assert ops.main(["cleanup", "--hours", "5"]) == 5 and ops.main(["cleanup"]) == 24
    monkeypatch.setattr(ops, "distribute", lambda role, to: 0)
    assert ops.main(["distribute", "gideon_test", "--to", "server-remote"]) == 0
