# Test-only PostgreSQL on 1.4

> Requirement: temporary databases for full test runs and account-pool backup restore checks live on Ubuntu4 (1.4), in its Docker; each run creates its own database.
> Feature card `docs/features/test-pg.md`; code and deploy scaffold `services/test_pg/`; knowledge `knowledge/gideon-ubuntu/test-pg-1-4.md`.

## Off-the-shelf evaluation

- Candidates: ① official `postgres` image; ② `pgvector/pgvector` image (already used by devharness-pglane on 1.4, already local); ③ PG binaries per machine (current: `tests/pgtmp.py` initdb temp clusters, server would need a user-space source build); ④ NAS PG (where the production personal / gideon DBs are).
- Maintenance: ①② active upstream; ③ per machine; ④ production, not for throwaway DBs.
- License: PostgreSQL License (pgvector too), free.
- Security: container bound to the 10.0.1.4 LAN address; `pg_hba.conf` rejects superuser over TCP, business roles only from friday / server / mac; excluded from watchtower; no passwords in the repo.
- Decision: use it — the same image digest as devharness-pglane (17.11, glibc / en_US.utf8, same major and collation as the NAS's 17.12, no pull), in a separate container and volume, leaving the harness one alone.

## What was built

| Item | Value |
| --- | --- |
| Container | `gideon-testpg`, `~/services/gideon-testpg/` (compose / `conf/pg_hba.conf` (directory mounted; a single-file mount pins the old inode) / bin identical to the repo, checked by `ops.py diff`; after `up` hba is reloaded and `pg_hba_file_rules` checked for errors), volume `gideon-testpg_pgdata` on 1.4's local disk |
| Listen | `10.0.1.4:5442` (LAN only; the router doesn't forward it) |
| Access | `pg_hba.conf`: socket trust (`docker exec` only); superuser `postgres` rejected over TCP; business roles only from friday `.9`, server `.6` and the home subnet (mac has no fixed IP; narrow to /32 if it gets a DHCP reservation); rest rejected; all scram-sha-256 |
| Switch-to roles | `gideon_admin` / `gideon_rw` / `gideon_ro`: no login, no privileges, granted only to `gideon_test` (test DBs are owned by `gideon_admin`; databases of all three are cleaned daily) |
| Roles | `gideon_test` (full tests, connection limit 44), `pool_verify` (pool restore check, 8); both `LOGIN CREATEDB NOSUPERUSER NOCREATEROLE`: create only, and only owners drop, so only their own |
| Passwords | in `~/.pgpass` on the machine that uses them (`ops.py passwd` generates, computes the SCRAM hash client side and sends it to 1.4 over ssh stdin (no plaintext in SQL / server logs), writes locally and reads back with a real login; no rollback, rerun `--rotate` to converge; `distribute` sends over ssh stdin to the other machine, locked, new line first); 1.4 keeps only scram hashes; superuser password only in 1.4 `.env` (600), for init only |
| Small-host settings | `mem_limit=memswap_limit=640m`, `shared_buffers=96MB`, `max_connections=60`, `work_mem=4MB`, `maintenance_work_mem=32MB`, `effective_cache_size=256MB`, `fsync=off`, `full_page_writes=off`, `synchronous_commit=off`, `autovacuum_max_workers=2` |
| Autostart | `restart: unless-stopped` + docker.service enabled on 1.4 |
| Cleanup | `bin/cleanup.sh`: `DROP ... WITH (FORCE)` for the two roles' databases older than 24h (mtime of the DB dir's `PG_VERSION`); run daily from server's cron via `ops.py cleanup` (1.4 has no Gideon clone) |
| Patrol | `ops.py status` reads back container / health / memory and swap limits / restart policy / exactly one port bound to the LAN / role attributes (login, superuser, createrole, replication, RLS, connection limit) / free memory; anything wrong or unreadable → rc=1 |

Registry: `config/machines.toml` ubuntu4 roles + `probe_ports` 5442 (`hosts.reachability` probes it); `config/services.toml` cron `test-pg-cleanup` on server, log `~/.local/state/gideon/test-pg-cleanup.log`, service-health warns after 50h without success. Pool restore check wiring is a separate item (gideon-accounts-dev); full tests **won't be connected** (see `test-pg-suite.md`), so `gideon_test` and the switch-to roles currently have no user.

## Verified on 1.4

See knowledge card `test-pg-1-4.md`: `up` read back all ok; `selftest` connects for real as both roles (create / read / drop own DB, can't drop each other's); concurrent load of 12 gideon_test + 1 pool_verify DBs (300k rows + indexes): container peak ~296MiB / 640MiB, other containers essentially unchanged; `cleanup --hours 24` leaves new DBs, `--hours 0` drops all; superuser / unknown roles from friday are rejected by pg_hba. The daily cron cleanup runs from server.

## Source of truth and periodic checks

Truth = the three files in `services/test_pg/` (the 1.4 runtime dir is a copy, `ops.py diff`); 1.4 docker / free memory per `ops.py status`. Image pinned by digest; revisit when the NAS moves to PG 18.

## Deriving facts that change

Free memory is read each time (`free -m`). Connection limits (44 + 8 + ops headroom = 60) and `max_connections` are in `ops.py` `ROLES_SQL` / compose, one place each: change both (tests lock). Tighten pg_hba if the mac gets a fixed IP.

## Agent fallback

Deterministic (docker / psql / cron), no model, no `gideon.agents.runner`; can't judge (1.4 unreachable, unhealthy) → `status` / `cleanup` rc≠0 and service-health tells Alex.

## Change / failure handling

- If devharness-pglane is removed later, the image is still referenced by this container; merging the two is a separate question.
- 1.4 crash / power loss: with `fsync=off` the cluster may corrupt ⇒ `ops.py up --reset` (down -v, rebuild; only throwaway DBs) then `passwd` for both roles (reuses `~/.pgpass`, fixes the hashes on 1.4).
- Databases left by killed tests: older than 24h are removed daily; urgent: `ops.py cleanup --hours 1`.
- Memory pressure: lower `mem_limit` / `max_connections` in compose and here, `ops.py up`.
- Switching the pool check to this DB belongs to the pool repo; full tests stay off it (`test-pg-suite.md`).
