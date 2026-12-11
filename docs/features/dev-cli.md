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
- `hook` event choices come from `hooks.EVENTS` (the single list); unknown events rc 2, locked by a test.
- `deploy env-check`: calls `envreg.py`, same check as `pushgate.prepush`; `deploy apply --since <sha>`: `deploy` card.
- `backlog add --card`/`cards`: checked against `docs/features/*.md`; `backlog recast`/`intake`: `backlog-knowledge` card; `dispatch unpark`: `dispatch-repair.md`.
- `review [--base REF]` (`dev-review` card, rc by whether it ran); `fleet probe|show` (`fleet` card); `ask <expert> --task-file F` (`ask` card); `gate check` (`gate-hardening` card).
- `expert context --expert <id> [--capability <cap>]` / `expert check` (`expert-gate` card): prints the expert read pack with receipts, checks sizes and catalog coverage.
- `catalog refresh|status` (`catalog` card); `logs prune` (`nasprune` card); `disk clean` (`diskclean` card); `swscan [--fleet]` (`swscan` card); `sessions distill|candidates` (`sessions` card).
- `pool pick|order-show|order-set|board`; `mistakebook stats|audit|flag` (`mistakebook.md`).
