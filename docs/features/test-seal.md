+++
id = "test-seal"
title = "Test network seal"
summary = "The repo-root conftest.py gives tests/ and services/ the network seal, GIDEON_HOST_ID=mac and a temporary state dir."
expert = "gideon-dev"
paths = ["conftest.py", "tests/outbound.py", "tests/conftest.py", "services/test_outbound_seal.py"]
design = ["rules/testing/testing.no-outbound.md", "docs/design/test-hygiene.md"]
tests = ["tests/conftest.py", "tests/test_backlog_db.py", "services/test_outbound_seal.py"]
+++
- From collection to session teardown, external socket connections and directly launched external commands of the test process are blocked; a violation fails pytest. It applies when service tests run alone too (regression: a standalone pytest collecting only services/; it turns red if the seal shrinks back to the tests/ subtree).
- Throwaway PG runs over a temporary Unix socket via the `pg_cluster` / `pgdb` fixtures (`pgdb` drops its database after the test); each pytest process has its own temp dir, removed whole at the end (`scratch` card). The test backlog is fixed to `GIDEON_BACKLOG_STORE=file`.
- Remotes use a fake runner; on-device acceptance goes into `progress.md`. Temporary environment and run boundaries: see the design doc.
