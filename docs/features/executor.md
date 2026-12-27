+++
id = "executor"
title = "Capability executor and gideon CLI"
summary = "Every capability call goes through core/executor.py: local runs_on, enabled status, identity, params, request_id idempotency, mutual exclusion, receipts; bin/gideon is the only entry point."
expert = "gideon-dev"
paths = ["src/gideon/core/**", "src/gideon/cli.py", "src/gideon/__init__.py", "bin/gideon"]
design = ["docs/dev/workflow.md", "docs/generated/capabilities.md", "docs/design/identity-accounts.md", "docs/design/executor-writeflow.md", "docs/design/writeretry.md"]
tests = ["tests/test_core.py", "tests/test_identity.py", "tests/test_writeflow.py"]
+++
- Entry: `bin/gideon run|caps|receipts|agent` (`src/gideon/cli.py`) -> `core/executor.py`.
- `bin/gideon catalog search|show`: read-only queries of the expert capability catalog, ⛔ not via the executor (no side effects,
  no request_id) -- logic in `gideon.dev.catalog` (see the `catalog` card); `cli.py` is only a thin wrapper.
- `bin/gideon say`: also a thin wrapper passing through to `gateway.say.say` -- logic (candidate experts, routing, dispatch,
  semantic-reply fallback) in the `say` card; ⛔ not via the executor (it dispatches expert sessions, not a registered capability).
- `bin/gideon face …`: thin forward to `gideon.face.__main__` (enroll / propose / name / purge / status / recognize); logic in the `face-id` card; ⛔ not via the executor (DMs go through notify.owner_push via the executor).
- `bin/gideon secret put|get-to-file|refresh|digest`: thin wrapper; logic in `secretstore.py` (see the `secret-store` card); ⛔ not via the executor.
- The order of one call is documented at the top of executor, ⛔ don't reorder: placement -> status -> identity -> params -> idempotency -> mutual exclusion -> handler -> verify read-back.
- Failure before the side effect = failed (`BeforeEffectError`); errors after it = unknown, ⛔ never rerun automatically; replaying the same request_id returns the old receipt.
- Receipts live in local SQLite (`core/store.py`); identity comes only from the principal (`core/identity.py`); forms of address only identify who a message is about.
- People in mail are identified by account (`identity.mailbox` / `mail_actor`, registered in `actors.toml [[account]]`; a "Sam Lee" signature on the owner's mailbox is still Alex), see `docs/design/identity-accounts.md`.
- Changing execution order / idempotency logic: run `tests/test_core.py` first and a `bin/gideon-dev mutate` for key defences.
- `gideon ask` (cli.py): when Qwen is busy / unavailable it degrades to Codex -> agy -> Claude text answers, and only then suggests `gideon run`.
- `Executor.prepare`: validates + normalizes only, no execution (used by the gateway before holding writes); time params accept the normalized HH:MM:SS fed back.
- Write capabilities go through the generic write graph `core/writeflow.py` (read-back backs off and reads again).
