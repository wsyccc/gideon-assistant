+++
id = "test-pg"
title = "Test-only PostgreSQL on ubuntu4 (gideon-testpg)"
summary = "A memory-capped PG 17 container on ubuntu4 (10.0.1.4:5442) for temporary DBs to verify account-pool backup restores (the full test suite doesn't use it); two non-superuser roles, leftovers cleaned daily."
expert = "gideon-ubuntu"
paths = ["services/test_pg/**"]
design = ["docs/design/test-pg.md"]
tests = ["services/test_pg/test_ops.py"]
+++
- All decisions and measurements on container / roles / memory limit / pg_hba allowlist / daily cleanup are in the design doc.
- Operate only via `services/test_pg/ops.py` (up / passwd / distribute / selftest / cleanup / status / diff); passwords only in `~/.pgpass` on the machines that use it, ⛔ never in the repo.
- ⛔ Don't touch dev-harness's `devharness-pglane` (Alex decides its fate).
