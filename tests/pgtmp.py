# -*- coding: utf-8 -*-
"""Throwaway PostgreSQL for tests: never connects to the real NAS.

Order for finding a PG runtime: GIDEON_TEST_PG_BIN -> `~/.local/opt/postgresql@{16,17}/bin` (a source-built user-space
PG, used on server without root, see below) -> brew's postgresql@17/16/18 -> /usr/lib/postgresql/*/bin (initdb / pg_ctl /
postgres / psql must all exist) -> local docker with a postgres:17-alpine image and a running daemon. Startup: initdb in
a temp dir, unix socket only (no TCP listener), one cluster per test session, a new DB per test; roles mirror the real DB (gideon_admin owns the schema, not a superuser,
gideon_rw / gideon_ro).

None found: if this machine is a `dev_clone` machine in `config/machines.toml` (mac / rusty / server, where pre-push runs
the full suite) -> fail with install instructions (`INSTALL_HINT`); otherwise -> skip with the reason.

Real incident: an old version failed only on mac and let server skip silently — server actually ran pre-push and pushed a
bad commit (a migration not synced into test assertions) to origin/main; the PG tests' red never stopped it. dev_clone
machines must either really run or go red, never "skip and stay green".

## Really installing PG on server without root (measured)
Unpacking the .deb from `apt-get download postgresql-16` doesn't work: Ubuntu's postgres binaries are built with
`--disable-rpath` and `--datadir=/usr/share/postgresql/16` baked in; without root `/usr/share` isn't writable, so it can't be relocated.
What really works is building a fully relocatable install from source —

    curl -sSL -o /tmp/pg.tar.bz2 https://ftp.postgresql.org/pub/source/v16.15/postgresql-16.15.tar.bz2
    cd /tmp && tar xjf pg.tar.bz2 && cd postgresql-16.15
    ./configure --prefix="$HOME/.local/opt/postgresql@16" --without-icu --without-ldap \
                --without-systemd --without-selinux --with-openssl
    make -j"$(nproc)" && make install

Only needs `build-essential` + `libreadline-dev` + `zlib1g-dev` (+ optional `libssl-dev`); no sudo, no system service,
nothing under `/usr`. Afterwards `~/.local/opt/postgresql@16/bin/{initdb,pg_ctl,postgres,psql}` is `find_bin()`'s first
candidate here.
"""
from __future__ import annotations

import atexit
import glob
import os
import signal
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from gideon.dev import backlogdb as BD

NEEDED = ("initdb", "pg_ctl", "postgres", "psql")
IMAGE = "postgres:17-alpine"
#: Disk-write trimming for throwaway DBs: 1MB WAL segments (default 16MB, ~100MB of segment files per run) + no replication WAL + a small WAL cap (max 24MB)
WAL_SEGSIZE_MB = 1
LEAN_OPTS = "-c wal_level=minimal -c max_wal_senders=0 -c min_wal_size=8MB -c max_wal_size=24MB"
ROLES_SQL = "CREATE ROLE gideon_admin LOGIN; CREATE ROLE gideon_rw LOGIN; CREATE ROLE gideon_ro LOGIN;"
#: Install instructions given when a dev_clone machine (config/machines.toml) has no PG runtime; unregistered machines get the fallback hint.
INSTALL_HINT = {
    "mac": "brew install postgresql@17 (or start Docker and pull postgres:17-alpine)",
    "rusty": "brew install postgresql@17 (or start Docker and pull postgres:17-alpine)",
    "friday": "brew install postgresql@17 (the dispatch host / pre-push runs here, PG tests must really run)",
    "server": "with sudo: sudo apt install postgresql-16; without sudo (and not in the docker group, so no Docker either): "
              "build from source into ~/.local/opt/postgresql@16 (ready-made commands in this module's docstring, measured; "
              "no root, nothing under /usr — the deb binaries are built with --disable-rpath and a hard-coded /usr/share datadir, "
              "so unpacking the .deb without root doesn't work)",
}


def real_host() -> str:
    try:
        from gideon.hostid import host_id
        return host_id()
    except Exception:  # noqa: BLE001
        return "unknown"


def find_bin() -> Path | None:
    env = os.environ.get("GIDEON_TEST_PG_BIN", "")
    cands = [env] if env else []
    home = os.path.expanduser("~")
    cands += [f"{home}/.local/opt/postgresql@{v}/bin" for v in (16, 17, 18)]
    cands += [f"/opt/homebrew/opt/postgresql@{v}/bin" for v in (17, 16, 18)]
    cands += [f"/usr/local/opt/postgresql@{v}/bin" for v in (17, 16, 18)]
    cands += sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)
    for c in cands:
        if c and all((Path(c) / n).is_file() for n in NEEDED):
            return Path(c)
    return None


def docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        p = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0


STALE_SECONDS = 3 * 3600      # gpg* temp clusters older than this count as leftovers of interrupted runs (a test session takes far less than 3h)


def _kill_pid(pid: int) -> None:
    if pid <= 1:    # 0 would signal the whole process group; never let it through
        return
    try:
        os.kill(pid, signal.SIGQUIT)    # postgres immediate shutdown
    except OSError:
        pass


def sweep_stale(max_age: float = STALE_SECONDS, tmp: str | None = None, now: float | None = None) -> list[str]:
    """Sweep stale temp PG leftovers (when tests are interrupted the DB isn't stopped; server once accumulated 25 x ~750MB + GBs of /tmp).
    Only touches dirs under `<tmp>/gpg*` with data/postmaster.pid or past the age; returns the dirs cleaned."""
    tmp = tmp or tempfile.gettempdir()
    now = time.time() if now is None else now
    out = []
    for d in glob.glob(os.path.join(tmp, "gpg*")):
        try:
            if not os.path.isdir(d) or now - os.stat(d).st_mtime < max_age:
                continue
            pidf = os.path.join(d, "data", "postmaster.pid")
            if os.path.isfile(pidf):
                with open(pidf) as f:
                    _kill_pid(int(f.readline().strip() or 0))
            shutil.rmtree(d, ignore_errors=True)
            out.append(d)
        except (OSError, ValueError):
            continue
    return out


WATCHDOG = ('while kill -0 "$1" 2>/dev/null; do sleep 3; done; '
            '"$2" -D "$3/data" -m immediate stop >/dev/null 2>&1; rm -rf "$3"')


def pg_env(base: dict | None = None) -> dict:
    """Environment for starting PG: set LC_ALL=C if unset. On macOS a postmaster started without a locale becomes multithreaded and dies
    ("postmaster became multithreaded during startup / Set the LC_ALL") — headless dispatch sessions have no
    LANG / LC_ALL, so every PG test errors there."""
    env = dict(os.environ if base is None else base)
    if not env.get("LC_ALL"):
        env["LC_ALL"] = "C"
    return env


def short_tmp(nested: int = 0) -> str | None:
    """Parent dir for a cluster: None (the normal TMPDIR) if its unix socket path fits, else /tmp. The OS limit is 103 bytes on
    macOS, and its default TMPDIR (/var/folders/…) plus the per-run dirs of pytest-xdist goes past that. nested = extra path bytes."""
    room = len(os.fsencode(tempfile.gettempdir())) + nested + len("/gpgxxxxxxxx/.s.PGSQL.5432")
    return None if room <= 100 else "/tmp"


class Cluster:
    """One per session; psql_argv(user, db) gives the psql command prefix to connect (SQL via stdin, the same path as production)."""

    def __init__(self):
        self.bin = find_bin()
        self.ctr = ""
        self.dir = ""
        if self.bin is None and not docker_ok():
            raise RuntimeError("no PG runtime")

    def start(self) -> "Cluster":
        if self.bin is not None:
            sweep_stale()
            self.dir = tempfile.mkdtemp(prefix="gpg", dir=short_tmp())        # unix socket paths have a length limit; don't nest too deep
            self._guard()
            data = os.path.join(self.dir, "data")
            env = pg_env()
            subprocess.run([str(self.bin / "initdb"), "-D", data, "-U", "postgres", "-A", "trust", "--no-sync",
                            "-E", "UTF8", "--locale=C", f"--wal-segsize={WAL_SEGSIZE_MB}"], check=True,
                           capture_output=True, env=env)
            subprocess.run([str(self.bin / "pg_ctl"), "-D", data, "-w", "-l", os.path.join(self.dir, "log"),
                            "-o", f"-k {self.dir} -c listen_addresses='' -F {LEAN_OPTS}", "start"], check=True,
                           capture_output=True, env=env)
        else:
            self.ctr = "gideon-test-pg-" + secrets.token_hex(4)
            subprocess.run(["docker", "run", "-d", "--rm", "--name", self.ctr, "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
                            IMAGE], check=True, capture_output=True, timeout=60)
            for _ in range(60):
                p = subprocess.run(["docker", "exec", self.ctr, "pg_isready", "-U", "postgres"], capture_output=True)
                if p.returncode == 0:
                    break
                time.sleep(0.5)
        self.sql("postgres", "postgres", ROLES_SQL)
        return self

    def _guard(self) -> None:
        """Normal / failure / SIGTERM / SIGKILL — the DB must always be stopped: atexit + signals + a parent-gone watchdog."""
        atexit.register(self.stop)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            prev = signal.getsignal(sig)

            def handler(signum, frame, prev=prev):
                self.stop()
                if callable(prev):
                    prev(signum, frame)
                else:
                    signal.signal(signum, signal.SIG_DFL)
                    os.kill(os.getpid(), signum)
            try:
                signal.signal(sig, handler)
            except ValueError:      # not the main thread
                pass
        self.watchdog = subprocess.Popen(["sh", "-c", WATCHDOG, "sh", str(os.getpid()),
                                          str(self.bin / "pg_ctl"), self.dir],
                                         start_new_session=True, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self) -> None:
        if self.bin is not None and self.dir:
            subprocess.run([str(self.bin / "pg_ctl"), "-D", os.path.join(self.dir, "data"), "-m", "immediate", "stop"],
                           capture_output=True)
            shutil.rmtree(self.dir, ignore_errors=True)
            wd = getattr(self, "watchdog", None)
            if wd is not None and wd.poll() is None:
                wd.terminate()
        if self.ctr:
            subprocess.run(["docker", "rm", "-f", "-v", self.ctr], capture_output=True)

    def psql_argv(self, user: str, db: str) -> list[str]:
        args = ["-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", db]
        if self.bin is not None:
            return [str(self.bin / "psql"), "-h", self.dir, *args]
        return ["docker", "exec", "-i", self.ctr, "psql", *args]

    def pg(self, user: str, db: str, timeout: float = 20) -> BD.Pg:
        return BD.Pg(self.psql_argv(user, db), timeout=timeout)

    def sql(self, user: str, db: str, sql: str) -> str:
        return self.pg(user, db).run(sql)

    def drop_db(self, name: str) -> None:
        """Drop the DB after the test (FORCE kicks leftover connections); a failed drop does not fail the test — the whole cluster is removed at the end anyway."""
        try:
            self.sql("postgres", "postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE);")
        except (BD.DbError, OSError, subprocess.SubprocessError):
            pass

    def new_db(self) -> str:
        """New DB + schema gideon (owned by gideon_admin), same as created on the NAS by the owner."""
        name = "g_" + secrets.token_hex(5)
        self.sql("postgres", "postgres", f"CREATE DATABASE {name} OWNER gideon_admin;")
        self.sql("postgres", name, "CREATE SCHEMA gideon AUTHORIZATION gideon_admin; "
                                   "REVOKE CREATE ON SCHEMA public FROM PUBLIC;")
        return name
