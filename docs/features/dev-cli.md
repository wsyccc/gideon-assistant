+++
id = "dev-cli"
title = "gideon-dev command entry"
summary = "bin/gideon-dev -> src/gideon/dev/cli.py, argument parsing and dispatch only; the logic lives in each module (see the matching card)."
expert = "gideon-dev"
paths = ["src/gideon/dev/cli.py", "src/gideon/dev/__init__.py", "bin/gideon-dev"]
design = ["docs/dev/workflow.md"]
tests = ["tests/test_doc_flag_parity.py"]
+++
- Commands and flags are reconciled by `tests/test_doc_flag_parity.py`: update docs when adding/changing flags. Logic goes into the matching module with tests; default session ids: `agy-hooks` card.
- `hook` event choices come from `hookrecovery.EVENTS`; unknown events rc 2. The wrap-up CLI is independent of hooks and the relay engine.
- `deploy env-check`: calls `envreg.py`, same check as `pushgate.prepush`; `deploy apply --since <sha>`/`stagger`: `deploy` card.
- `backlog done` ends with `donelanded.check` (commit id already in origin/main; in a worktree also checks HEAD / dirty; ops does not check the tree; `push-gate` card).
- `backlog add --card`/`cards`: checked against `docs/features/*.md`; `backlog recast`/`intake`: `backlog-knowledge` card; `unblock`/`--until`: `backlog-unblock` card; `dispatch unpark`: `dispatch-repair.md`.
- `codex-hooks status|oneline [--cwd] [--session]` (`codex-hook-trust` card; `--session` checks a dispatch session dir, 10s per query).
- `review [--base REF] [--all-batches]` (`dev-review` card, rc by whether it ran); `fleet probe|show` (`fleet` card); `ask <expert> --task-file F` (`ask` card); `gate check` (`gate-hardening` card); `gate list|replay [--ledger D] [--month M] [--strict]` (`gate-registry` card).
- `expert context --expert <id> [--capability <cap>]` / `expert check` (`expert-gate` card): prints the expert read pack with receipts, checks sizes and catalog coverage.
- `catalog refresh|status` (`catalog` card); `logs prune` (`nasprune` card); `disk clean` (`diskclean` card); `scratch status|audit|sweep` (`scratch` card); `graph status|prune|selftest|flowcheck` (`flowgraph` card); `swscan [--fleet]` (`swscan` card); `sessions distill|candidates` (`sessions` card).
- `pool pick|order-show|board|retire` (retire lists / sets retirement, writes need `--confirm`); `pool reap --dry-run` previews flow tickets of dead processes, without it they are reclaimed, rc 1 on error.
- `pool env|install|upgrade-watch` are removed (the pool lives only on friday, installs and upgrades itself, Gideon uses its API; `model-accounts-handover` card).
- `mistakebook` (`mistakebook.md`).
- `dispatch status|order|pause|resume|drain`: when dispatch state is in the DB (`dispatch-state-db.md`) they read/write it directly instead of forwarding to the dispatch machine; DB unreachable / rejected → rc 1 (`status` too); `order` changed elsewhere first → rc 1 (`OrderConflict`).
