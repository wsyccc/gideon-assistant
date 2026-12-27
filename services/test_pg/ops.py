#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Operations entry for the "Gideon test-only PostgreSQL" on Ubuntu4 (1.4) (container gideon-testpg, listening on 10.0.1.4:5442).

There is no Gideon clone on 1.4, so the script runs on friday / server and feeds repo files to 1.4 over ssh; secrets land only in ~/.pgpass of the machine that uses them:

  ops.py up [--reset]          Push compose / conf/pg_hba.conf / cleanup.sh to 1.4, `docker compose up -d`, wait for healthy, reload hba and check for syntax errors,
                               create / correct the two service roles. --reset = down -v first (when the cluster will not start after a crash; it only holds throwaway DBs). Idempotent.
  ops.py passwd ROLE [--rotate]  Set a password for ROLE (gideon_test | pool_verify) and write **this machine's** ~/.pgpass:
                               an existing line for the role without --rotate → reused (only the hash on 1.4 is re-set); none / --rotate → a new password.
                               The password goes only over ssh stdin to psql and into this ~/.pgpass, ⛔ never into argv / output / the repo.
  ops.py distribute ROLE --to SSH_HOST  Write this machine's ~/.pgpass line for the role to SSH_HOST's ~/.pgpass over ssh stdin (when it uses the role too).
  ops.py selftest ROLE         Really connect to 1.4 as ROLE (this ~/.pgpass): not superuser, can create / drop its own DB, no one else's DB is droppable by it, temp DB fully removed.
  ops.py cleanup [--hours N]   Drop leftover DBs of the two service roles older than N hours (default 24) (bin/cleanup.sh, run on 1.4 over ssh). Daily cron.
  ops.py status                Read-only: container / health / memory limit / restart policy / port bound to LAN only / role attributes / DB count / free memory on 1.4; anything wrong → rc=1.
  ops.py diff                  Compare the three repo files byte for byte with the run directory on 1.4 (rc=1 = differences). Read-only.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

DIR = Path(__file__).resolve().parent
REMOTE_DIR = "services/gideon-testpg"          # relative to $HOME on 1.4
CONTAINER = "gideon-testpg"
HOST_IP = "10.0.1.4"
PORT = 5442
ROLES = ("gideon_test", "pool_verify")
#: repo file → same relative path in the run directory on 1.4 (none contain secrets)
TRACKED = ("docker-compose.yml", "conf/pg_hba.conf", "bin/cleanup.sh")
MEM_LIMIT_BYTES = 640 * 1024 * 1024
#: expected attributes of the service roles (status reads each back): connection caps so 12 test DBs + 1 restore-check DB do not crowd each other out
#: (max_connections=60, ~8 left for ops / autovacuum; a test locks sum ≤ 60 − 8).
ROLE_CONN_LIMIT = {"gideon_test": 44, "pool_verify": 8}
#: non-login roles, granted only to gideon_test: meant for permission switching in the full test run, not adopted after trial (docs/design/test-pg-suite.md), no user at present
HELPER_ROLES = ("gideon_admin", "gideon_rw", "gideon_ro")
#: owner of the test databases (named by the test fixture when creating them)
DB_OWNER_ROLE = "gideon_admin"
#: role SQL (idempotent, no passwords): may only create DBs / drop its own (PG itself lets only the owner drop), ⛔ superuser / create role / replication / bypass RLS.
ROLES_SQL = """
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'gideon_test') THEN CREATE ROLE gideon_test LOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pool_verify') THEN CREATE ROLE pool_verify LOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'gideon_admin') THEN CREATE ROLE gideon_admin NOLOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'gideon_rw') THEN CREATE ROLE gideon_rw NOLOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'gideon_ro') THEN CREATE ROLE gideon_ro NOLOGIN; END IF;
END $$;
ALTER ROLE gideon_test LOGIN NOSUPERUSER CREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 44;
ALTER ROLE pool_verify LOGIN NOSUPERUSER CREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 8;
ALTER ROLE gideon_admin NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE gideon_rw NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE gideon_ro NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT gideon_admin, gideon_rw, gideon_ro TO gideon_test WITH INHERIT TRUE, SET TRUE;
REVOKE ALL ON DATABASE postgres FROM PUBLIC;
GRANT CONNECT ON DATABASE postgres TO gideon_test, pool_verify;
"""
PSQL = ["docker", "exec", "-i", CONTAINER, "psql", "-U", "postgres", "-d", "postgres", "-X", "-q", "-v", "ON_ERROR_STOP=1"]
#: passwords are urlsafe characters only (token_urlsafe alphabet): no escaping needed in SQL literals / ~/.pgpass lines; hand-edited ones with other characters are refused
PW_RE = re.compile(r"^[A-Za-z0-9_-]{20,}$")


def target() -> str:
    return f"alex@{HOST_IP}"


def ssh(args: list[str], stdin: bytes | None = None, run=subprocess.run, host: str | None = None,
        timeout: int = 240) -> subprocess.CompletedProcess:
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host or target(), *args],
               input=stdin, capture_output=True, timeout=timeout)


def _out(r) -> str:
    return r.stdout.decode(errors="replace") if isinstance(r.stdout, bytes) else (r.stdout or "")


def _err(r, secret: str = "") -> str:
    t = (r.stderr.decode(errors="replace") if isinstance(r.stderr, bytes) else (r.stderr or ""))[-500:]
    return t.replace(secret, "***") if secret else t


def psql(sql: str, run=subprocess.run, tuples: bool = False) -> subprocess.CompletedProcess:
    """Run SQL as superuser (socket trust) inside the container on 1.4; SQL goes over stdin (password stays out of argv)."""
    cmd = PSQL + (["-At"] if tuples else [])
    return ssh([" ".join(shlex.quote(a) for a in cmd)], sql.encode(), run)


# ---------- ~/.pgpass ----------

def pgpass_prefix(role: str) -> str:
    return f"{HOST_IP}:{PORT}:*:{role}:"


def merge_pgpass(text: str, role: str, password: str | None) -> str:
    """Replace the role's line with the new password (password=None removes it); other lines are kept. The password is urlsafe only, no escaping of : \\ needed."""
    keep = [ln for ln in text.splitlines() if ln and not ln.startswith(pgpass_prefix(role))]
    if password is not None:
        keep.insert(0, pgpass_prefix(role) + password)       # first: libpq takes the first match, so an earlier wildcard line cannot shadow it
    return "\n".join(keep) + ("\n" if keep else "")


def read_pgpass_password(text: str, role: str) -> str | None:
    for ln in text.splitlines():
        if ln.startswith(pgpass_prefix(role)):
            return ln[len(pgpass_prefix(role)):]
    return None


def pgpass_path() -> Path:
    return Path.home() / ".pgpass"


@contextlib.contextmanager
def pgpass_lock(path: Path | None = None):
    """Exclusive lock on ~/.pgpass (held across read-modify-write, and across passwd's "change 1.4 + write here", so concurrent runs for a role cannot interleave)."""
    p = path or pgpass_path()
    with open(p.with_name(p.name + ".lock"), "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def scram_verifier(password: str, salt: bytes | None = None, iterations: int = 4096) -> str:
    """PostgreSQL SCRAM-SHA-256 password hash (computed client-side): the plain password never enters SQL; the server log (failed statements are logged whole) sees only the hash."""
    salt = salt or secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    def b64(b: bytes) -> str:
        return base64.b64encode(b).decode()
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(hashlib.sha256(client_key).digest())}:{b64(server_key)}"


def login_ok(role: str, password: str, connect=None) -> bool:
    """Read-back: really connect to 1.4 with this password (unreadable / unreachable → False)."""
    try:
        if connect is None:
            import psycopg
            connect = psycopg.connect
        with connect(host=HOST_IP, port=PORT, user=role, dbname="postgres", password=password, connect_timeout=10) as c:
            return c.execute("SELECT 1").fetchone()[0] == 1
    except Exception:                                          # broad on purpose: any failure to connect means not read back, the caller reports failure
        return False


def write_pgpass(role: str, password: str | None, path: Path | None = None, locked: bool = False) -> None:
    """Read-modify-write under the lock (two roles set at once lose no line), unique temp file, fsync then atomic replace; mode 600.
    locked=True: the caller already holds pgpass_lock (flock is not reentrant on another fd, so do not take it again)."""
    p = path or pgpass_path()
    with contextlib.nullcontext() if locked else pgpass_lock(p):
        old = p.read_text() if p.exists() else ""
        fd, tmp = tempfile.mkstemp(prefix=p.name + ".", dir=p.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(merge_pgpass(old, role, password))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


# ---------- commands ----------

def _check_role(role: str) -> None:
    if role not in ROLES:
        raise SystemExit(f"role must be one of {' / '.join(ROLES)}")


def push_files(run=subprocess.run) -> int:
    """Push the three repo files through tar over stdin (the repo copy wins); .env and data are left alone."""
    tar = subprocess.run(["tar", "-C", str(DIR), "-cf", "-", *TRACKED], capture_output=True)
    if tar.returncode:
        sys.stderr.write("tar failed\n")
        return 1
    r = ssh([f"mkdir -p {REMOTE_DIR}/bin {REMOTE_DIR}/conf && tar -C {REMOTE_DIR} -xf - && chmod +x {REMOTE_DIR}/bin/cleanup.sh"],
            tar.stdout, run)
    if r.returncode:
        sys.stderr.write(_err(r))
    return r.returncode


def up(reset: bool = False, run=subprocess.run) -> int:
    if push_files(run):
        return 1
    # .env: the superuser password lives only on 1.4 (chmod 600), for container init; generated only if missing, never touched otherwise.
    gen = (f"cd {REMOTE_DIR} && umask 077 && [ -f .env ] || "
           f"printf 'POSTGRES_PASSWORD=%s\\n' \"$(head -c 24 /dev/urandom | base64 | tr -d '/+=\\n')\" > .env")
    steps = [gen]
    if reset:
        steps.append(f"cd {REMOTE_DIR} && docker compose down -v")
    steps.append(f"cd {REMOTE_DIR} && docker compose up -d --wait --wait-timeout 120")
    for cmd in steps:
        r = ssh([cmd], None, run)
        if r.returncode:
            sys.stderr.write(_err(r))
            return 1
    # hba is a mounted directory: PG must re-read after a file change; after reload check the rules have no syntax error (PG keeps the old rules, which must be reported)
    r = psql("SELECT pg_reload_conf();", run)
    if r.returncode:
        sys.stderr.write(_err(r))
        return 1
    r = psql("SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL;", run, tuples=True)
    if r.returncode or _out(r).strip() != "0":
        sys.stderr.write(f"pg_hba.conf has a syntax error or is unreadable (rc={r.returncode}, bad rules {_out(r).strip() or '?'}), PG still uses the old rules\n")
        return 1
    r = psql(ROLES_SQL, run)
    if r.returncode:
        sys.stderr.write(_err(r))
        return 1
    print("up ok: container healthy, hba reloaded without syntax errors, roles corrected; set passwords with `passwd <role>`")
    return status(run)


def passwd(role: str, rotate: bool = False, run=subprocess.run, path: Path | None = None, connect=None) -> int:
    """Order: change 1.4 first (send only the SCRAM hash, over stdin) → write this machine → log in with the password to read back; ~/.pgpass lock held throughout.
    A failed or unclear step (ssh dropped) does **not** roll back this machine (rolling back when 1.4 did change would restore a dead password); report failure instead:
    rerunning `passwd ROLE --rotate` converges (idempotent; only a successful real login counts)."""
    _check_role(role)
    p = path or pgpass_path()
    with pgpass_lock(p):
        have = read_pgpass_password(p.read_text(), role) if p.exists() else None
        if have and not rotate and not PW_RE.match(have):
            sys.stderr.write(f"the password for {role} in this ~/.pgpass was not generated by this tool (20+ of letters, digits, _ - only); regenerate with --rotate\n")
            return 1
        pw = have if (have and not rotate) else secrets.token_urlsafe(24)
        r = psql(f"ALTER ROLE {role} PASSWORD '{scram_verifier(pw)}';", run)          # send only the hash, no plain text in SQL / server log
        if r.returncode:
            sys.stderr.write(_err(r, pw) + f"\npassword state on 1.4 unknown: rerun `passwd {role} --rotate`\n")
            return 1
        if pw != have:
            try:
                write_pgpass(role, pw, p, locked=True)
            except OSError as e:
                sys.stderr.write(f"changed on 1.4 but writing this ~/.pgpass failed ({e}); rerun `passwd {role} --rotate`\n")
                return 1
    if not login_ok(role, pw, connect):
        sys.stderr.write(f"read-back failed: cannot log in to {role} on 1.4 with this machine's password; rerun `passwd {role} --rotate`\n")
        return 1
    print(f"{role}: {'reused the password in this ~/.pgpass and re-set the hash on 1.4' if pw == have else 'new password generated'}; this ~/.pgpass written, real login read back ok (password not printed)")
    return 0


def distribute(role: str, to_host: str, run=subprocess.run, path: Path | None = None) -> int:
    _check_role(role)
    p = path or pgpass_path()
    pw = read_pgpass_password(p.read_text(), role) if p.exists() else None
    if not pw or not PW_RE.match(pw):
        sys.stderr.write(f"no valid password line for {role} in this ~/.pgpass; run `passwd {role}` here first\n")
        return 1
    prefix = pgpass_prefix(role)
    # set -e: any failing step (read old file, write temp, replace) fails the whole run, so a partial file never overwrites the target's other credentials;
    # mkdir lock stops two concurrent distributions overwriting each other (linux / macOS); awk filters on a literal line prefix (not substring); new line first.
    script = ("set -eu; umask 077; f=\"$HOME/.pgpass\"; touch \"$f\"; l=\"$f.lock.d\"; n=0; "
              "until mkdir \"$l\" 2>/dev/null; do n=$((n+1)); [ $n -le 100 ] || { echo 'no pgpass lock after 10s' >&2; exit 1; }; sleep 0.1; done; "
              "trap 'rmdir \"$l\"' EXIT; t=$(mktemp \"$f.XXXXXX\"); trap 'rm -f \"$t\"; rmdir \"$l\"' EXIT; "
              f"cat > \"$t\"; awk -v p={shlex.quote(prefix)} 'index($0, p) != 1' \"$f\" >> \"$t\"; "
              "chmod 600 \"$t\"; mv \"$t\" \"$f\"")
    r = ssh([script], (prefix + pw + "\n").encode(), run, host=to_host)
    if r.returncode:
        sys.stderr.write(_err(r, pw))
        return 1
    print(f"password line for {role} written to ~/.pgpass on {to_host} (password not printed)")
    return 0


def selftest(role: str, connect=None) -> int:
    """Really connect to 1.4 as role (libpq reads this ~/.pgpass). Only touches its own temp DB and always drops it; "cannot drop others' DBs" is judged read-only from the catalog,
    never by trying to drop another role's DB (with a misconfigured role that would destroy a DB in use). Unreadable → rc=1."""
    _check_role(role)
    if connect is None:
        import psycopg                                       # present in the repo venv (as for graphpg)
        connect = psycopg.connect
    name = f"selftest_{role}_{secrets.token_hex(4)}"
    ok = True

    def say(good: bool, msg: str) -> None:
        nonlocal ok
        ok = ok and good
        print(("ok   " if good else "FAIL ") + msg)

    kw = dict(host=HOST_IP, port=PORT, user=role, dbname="postgres", connect_timeout=10, autocommit=True)
    with connect(**kw) as c:
        row = c.execute("SELECT current_user, (SELECT rolsuper OR rolcreaterole OR rolreplication OR rolbypassrls "
                        "FROM pg_roles WHERE rolname = current_user)").fetchone()
        say(row[0] == role and row[1] is False, f"logged in as {role}, not superuser / no create role / no replication / no RLS bypass")
        c.execute(f'CREATE DATABASE "{name}"')                   # a failed create (incl. duplicate name) raises here, so finally never drops someone else's DB
        try:
            n = c.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (name,)).fetchone()[0]
            say(n == 1, f"can create its own DB {name} (read back 1)")
        finally:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        n = c.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (name,)).fetchone()[0]
        say(n == 0, "temp DB fully removed (read back 0)")
        if role == "gideon_test":                                # the two steps the fixture really does: create with an owner, switch role; a failure raises
            owned = f"{name}_owned"
            c.execute(f'CREATE DATABASE "{owned}" OWNER {DB_OWNER_ROLE}')
            c.execute(f'DROP DATABASE IF EXISTS "{owned}" WITH (FORCE)')
            for helper in HELPER_ROLES:
                c.execute(f"SET ROLE {helper}")
                c.execute("RESET ROLE")
            n = c.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (owned,)).fetchone()[0]
            say(n == 0, f"can create / drop DBs owned by {DB_OWNER_ROLE} and switch to {' / '.join(HELPER_ROLES)}")
        # can drop ⇔ owner (or member of the owner role, even non-inherit SET ROLE only: MEMBER); no DB of anyone else (incl. template / postgres) may qualify.
        # gideon_test may create DBs owned by HELPER_ROLES; those count as its own (the daily cleanup takes them too).
        mine = [role, *(HELPER_ROLES if role == "gideon_test" else ())]
        n = c.execute("SELECT count(*) FROM pg_database d WHERE pg_has_role(current_user, d.datdba, 'MEMBER') "
                      "AND d.datdba NOT IN (SELECT oid FROM pg_roles WHERE rolname = ANY(%s))", (mine,)).fetchone()[0]
        say(n == 0, f"no DB of anyone else is droppable by {role} (read back {n})")
    return 0 if ok else 1


def cleanup(hours: int = 24, run=subprocess.run) -> int:
    r = ssh([f"MAXH={int(hours)} sh -s"], (DIR / "bin" / "cleanup.sh").read_bytes(), run)
    sys.stdout.write(_out(r))
    if r.returncode:
        sys.stderr.write(_err(r))
    return r.returncode


ROLE_ATTRS_SQL = ("SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolconnlimit "
                  "FROM pg_roles WHERE rolname IN ('gideon_test','pool_verify') ORDER BY 1;")
#: expected: can log in, not superuser, no create role, can create DB, no replication, no RLS bypass (t/f per column); connections per ROLE_CONN_LIMIT
ROLE_ATTRS_WANT = ["t", "f", "f", "t", "f", "f"]
#: per line: role name | can log in or has any privilege | gideon_test inherits and can SET ROLE | pool_verify is a direct or indirect member |
#: all direct members | roles it is itself a member of (must be empty: inherited privileges would distort permission tests)
HELPERS_SQL = ("SELECT r.rolname, r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls, "
               "pg_has_role('gideon_test', r.oid, 'USAGE') AND pg_has_role('gideon_test', r.oid, 'SET'), "
               "pg_has_role('pool_verify', r.oid, 'MEMBER'), "
               "coalesce((SELECT string_agg(m.rolname, ',' ORDER BY m.rolname) FROM pg_auth_members a "
               "JOIN pg_roles m ON m.oid = a.member WHERE a.roleid = r.oid), ''), "
               "coalesce((SELECT string_agg(g.rolname, ',' ORDER BY g.rolname) FROM pg_auth_members a "
               "JOIN pg_roles g ON g.oid = a.roleid WHERE a.member = r.oid), '') "
               "FROM pg_roles r WHERE r.rolname IN ('gideon_admin','gideon_rw','gideon_ro') ORDER BY 1;")


def status(run=subprocess.run) -> int:
    """Read-only read-back. All criteria are hard: any one unmet (or unreadable) → rc=1 (for patrol / cron)."""
    bad = 0

    def check(good: bool, msg: str) -> None:
        nonlocal bad
        bad |= 0 if good else 1
        print(("ok   " if good else "FAIL ") + msg)

    fmt = ("{{.State.Status}}|{{.State.Health.Status}}|{{.HostConfig.Memory}}|{{.HostConfig.MemorySwap}}|{{.HostConfig.RestartPolicy.Name}}|"
           "{{range $p, $b := .NetworkSettings.Ports}}{{$p}}={{range $b}}{{.HostIp}}:{{.HostPort}},{{end}};{{end}}")
    r = ssh([f"docker inspect {CONTAINER} --format {shlex.quote(fmt)}"], None, run)
    if r.returncode:
        check(False, f"cannot read {CONTAINER} (rc={r.returncode}): {_err(r).strip()}")
        return 1
    state, health, mem, swap, restart, ports = (_out(r).strip().split("|") + [""] * 6)[:6]
    check(state == "running" and health == "healthy", f"container {state} / {health}")
    check(mem.isdigit() and int(mem) == MEM_LIMIT_BYTES and swap.isdigit() and int(swap) == MEM_LIMIT_BYTES,
          f"memory / swap hard limit {mem} / {swap} (expected {MEM_LIMIT_BYTES} for both)")
    check(restart == "unless-stopped", f"restart policy {restart} (starts on boot)")
    check(ports.strip() == f"5432/tcp={HOST_IP}:{PORT},;", f"exactly one published port, bound to LAN only: {ports.strip()}")
    r = psql(ROLE_ATTRS_SQL, run, tuples=True)
    rows = [ln.split("|") for ln in _out(r).splitlines() if ln]
    check(r.returncode == 0 and [x[0] for x in rows] == sorted(ROLES), f"service roles {[x[0] for x in rows]}")
    check(r.returncode == 0 and all(x[1:7] == ROLE_ATTRS_WANT and int(x[7]) == ROLE_CONN_LIMIT[x[0]] for x in rows if len(x) == 8)
          and all(len(x) == 8 for x in rows),
          "role attributes: can log in / not superuser / no create role / can create DB / no replication / no RLS bypass / connection limit")
    r = psql(HELPERS_SQL, run, tuples=True)
    rows = [ln.split("|") for ln in _out(r).splitlines() if ln]
    check(r.returncode == 0 and rows == [[x, "f", "t", "f", "gideon_test", ""] for x in sorted(HELPER_ROLES)],
          "permission-switch roles: all three present / cannot log in, no privileges / gideon_test inherits and can switch / granted to no one else, member of nothing")
    mine = ",".join(f"'{x}'" for x in (*ROLES, *HELPER_ROLES))
    r = psql(f"SELECT count(*) FILTER (WHERE r.rolname IN ({mine})), "
             f"count(*) FILTER (WHERE r.rolname NOT IN ({mine},'postgres')) "
             "FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba WHERE d.datname NOT IN ('template0','template1','postgres');",
             run, tuples=True)
    check(r.returncode == 0 and re.fullmatch(r"\d+\|\d+", _out(r).strip()) is not None,
          f"service DB count (owned by service roles / by others): {_out(r).strip() or 'unreadable'}")
    r = ssh(["docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' " + CONTAINER + "; free -m | sed -n 2p"], None, run)
    lines = _out(r).strip().splitlines()
    check(r.returncode == 0 and len(lines) == 2 and lines[1].startswith("Mem:"), "memory read-back: " + (" | ".join(lines) or "unreadable"))
    return bad


def diff(run=subprocess.run) -> int:
    bad = 0
    for rel in TRACKED:
        r = ssh(["cat", f"{REMOTE_DIR}/{rel}"], None, run)
        if r.returncode:
            print(f"DIFF {rel}: unreadable on 1.4 (rc={r.returncode})")
            bad = 1
        elif r.stdout != (DIR / rel).read_bytes():
            print(f"DIFF {rel}: differs from the run directory on 1.4")
            bad = 1
        else:
            print(f"same {rel}")
    return bad


def main(argv: list[str]) -> int:
    a = list(argv)
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    cmd, rest = a[0], a[1:]
    if cmd == "up" and set(rest) <= {"--reset"}:
        return up("--reset" in rest)
    if cmd == "passwd" and rest and set(rest[1:]) <= {"--rotate"}:
        return passwd(rest[0], "--rotate" in rest[1:])
    if cmd == "distribute" and len(rest) == 3 and rest[1] == "--to":
        return distribute(rest[0], rest[2])
    if cmd == "selftest" and len(rest) == 1:
        return selftest(rest[0])
    if cmd == "cleanup" and (not rest or (len(rest) == 2 and rest[0] == "--hours" and rest[1].isdigit())):
        return cleanup(int(rest[1]) if rest else 24)
    if cmd == "status" and not rest:
        return status()
    if cmd == "diff" and not rest:
        return diff()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
