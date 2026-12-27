# Running the full test suite on the ubuntu4 test database: measured, decided not to

> **Decision**: not done. The full suite keeps using a temporary local `initdb` cluster on each machine (`tests/pgtmp.py`);
> the `gideon-testpg` on ubuntu4 (`test-pg.md`) is only for checking account-pool backup restores. The trial wiring was removed from the repo.

## Measurement (friday → ubuntu4, `-n 12` full suite)

| | local temporary cluster | ubuntu4 |
| --- | --- | --- |
| Time | 12.9 min | 24.6 min |
| Result | green (apart from the wiring's own tests, red because this run was forced local) | 7 failed + 90 error, all those checked being `connect_timeout=5` timeouts |

- Cause: the **disk of the ubuntu4 VM was saturated** (system IO pressure `full` 73–88%), slowing the other services on the same machine,
  so the acceptance "12 lanes without squeezing other containers" fails. Container memory peaked around 205MiB, other containers' memory didn't move.
- The cost is migration writes (a migrated database is about 10MB, 520 relations); median create / drop is only 0.6 s. At concurrency 1 / 2 about 1.3 s each (about 0.9 locally),
  still with occasional stalls of ten to twenty-odd seconds.
- Tried and not enough: slimming server WAL parameters (two runs 36 s / 104 s, no stable gain, reverted); reusing a database per lane and clearing only the schema (about twice as fast,
  but one `DROP SCHEMA CASCADE` hit the lock table limit).
- After completion and after forced stop, read back: zero leftover databases on ubuntu4.

## Two roads not taken

- Test database in memory (tmpfs tablespace in the ubuntu4 container, memory limit 640m → 1g): **not tested**, effect unknown.
- Only serial runs (server pre-push, single-file debugging) on ubuntu4: serial full-suite time not measured.

## Removed and kept

- Removed: `tests/pgremote.py` with its tests and the openings made for it in fixtures and the egress seal (test processes again connect only to the local temporary cluster).
- Kept: `dblock.HOLDER_SQL` filtering by current database (advisory locks are per database anyway, independent of which one is used).
- Kept: the three non-login roles `gideon_admin` / `gideon_rw` / `gideon_ro` on ubuntu4, and the code in `services/test_pg/` that creates, checks and cleans them.
  No consumer now; removing them means changing ubuntu4, which this decision leaves alone.

## Off-the-shelf evaluation

- Candidates: (1) reuse the existing `gideon-testpg` on ubuntu4; (2) keep a local `initdb` temporary cluster per machine (status quo); (3) the official postgres container during tests (local docker, a fallback path already exists).
- Maintenance: PostgreSQL and its official / pgvector images are active upstream.
- License: PostgreSQL License, free.
- Security: (2) opens only a unix socket, test processes don't go out.
- Conclusion: use as-is (2) — (1) measured twice as slow and slows services on ubuntu4.

## Source of truth and periodic checks

Which PG tests use = `tests/pgtmp.py`. The numbers are one reading and represent only the disk and configuration of ubuntu4 at that time.

## Deriving changing facts

If raised again, "is ubuntu4 fast enough" can't be extrapolated from a single lane: run the full suite at the real concurrency (on friday `pushgate.parallel_args` computes `-n`) and read `/proc/pressure/io` meanwhile.

## Agent fallback

All deterministic code paths, no model. Without a PG runtime, `pg_cluster` goes red on a dev_clone machine, no silent skip.

## What may change / failure handling

To retry after a disk change on ubuntu4: restore the wiring from git history, relax the connect timeout, rerun the table; switch on only if it meets the bar.
