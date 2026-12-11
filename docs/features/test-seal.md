+++
id = "test-seal"
title = "Test network seal"
summary = "tests/conftest.py installs a network seal for every test (sockets only to loopback; no ssh / curl / claude / pm2), GIDEON_HOST_ID=mac and a temporary state dir."
expert = "gideon-dev"
paths = ["tests/conftest.py", "services/conftest.py"]
design = ["rules/testing/testing.no-outbound.md"]
tests = ["tests/conftest.py", "tests/test_backlog_db.py"]
+++
- The only exception: psql to a unix socket under the system temp dir (the throwaway PG in `tests/pgtmp.py`, fixtures `pg_cluster` / `pgdb`); the backlog defaults to file mode `GIDEON_BACKLOG_STORE=file`.
- Remotes always use a fake `ctx.run`; node scripts may really run in a temp dir but never reach the network.
- Tests ⛔ may not write to the real claims ledger (`claims.claim`) or deny ledger (`denyledger._append`); conftest blocks it.
- No pm2: conftest pins `PM2_HOME` to `tmp_path/pm2-home`; the pm2 CLI auto-starts a God Daemon when it finds none and tests never reap it (200+ once piled up on server, exhausting memory and making the dispatcher defer for a whole day). Tests touching pm2 use doubles `deploy._pm2_jlist` / `_restart_pm2`; locked by `tests/test_core.py::test_outbound_seal_blocks_pm2`.
- On-device verification is not part of tests; it goes into progress.md as evidence.
- The dispatch memory guard `dispatch.available_mb` is pinned to None (otherwise full runs turn deferred depending on free memory); its own tests inject values.
- Repo-level git environment variables (`GIT_DIR` etc., list `GIT_LOCAL_ENV`) are cleared too: pre-push from a worktree carries them, and without clearing, temp repos' git would operate on the real repo.
- Throwaway PG leaves no leftovers: `pgtmp.Cluster.start` first sweeps leftovers older than 3h; atexit + signals + watchdog.
- Account-pool and mistake-book seal: removes `MODEL_ACCOUNTS_*` dir env, pins `AGENTKIT_HOST_ROOT` / `CODEX_AUTO_STATE_DIR` / `GIDEON_MODEL_ACCOUNTS_ENV` / `GIDEON_MISTAKEBOOK_PATH` to `tmp_path` (default `GIDEON_MISTAKEBOOK_OFF=1`), double `claudepool._probe`.
