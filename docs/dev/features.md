# Feature cards and read budget

Design decision: one short card per feature; the matching card must be read before changing code; the total required
reading per file is capped (to fit Qwen's context). Borrowed from a route-budget + `ceiling_reason` pattern and the
dev harness's one-page-per-item `docs/design/nav`; the code is Gideon's own (`src/gideon/dev/features.py`).

## What a card looks like

`docs/features/<id>.md`, TOML frontmatter (wrapped in `+++`), <= 3000 bytes per card:

```
+++
id = "relay"                                 # = file name, lowercase letters / digits / -
title = "Rate-limit watchdog"
summary = "One sentence"
expert = "gideon-dev"                        # owning expert (id from config/experts.toml)
paths = ["src/gideon/dev/relay.py"]          # files this card owns (globs, ** spans dirs); may include non-code like config/ rules/
design = ["docs/design/relay.md"]            # detailed design doc: read on demand, not part of the read pack; updating it or the card both count as sync
tests = ["tests/test_relay.py"]              # optional
+++
Body: entry points, where the criteria live, what to watch out for (a few lines; details go into design).
```

`expert` must be an id registered in `config/experts.toml` (checked by `bin/gideon-dev features check`); if no expert fits,
create one per `docs/dev/add-expert.md`; ⛔ don't dump everything on gideon-dev unless it truly is gideon-dev's own dev
infrastructure (executor, registry, commit gate and the like) rather than a decision in a specific home / host domain.

## Read pack and budget

The read pack for changing file F = `AGENTS.md` + `REVIEW_GUIDE.md` + global rules + path rules matching F + feature cards
matching F, rules and cards only. Still-open backlog items on those cards are ⛔ not in the required reading;
`render_pack` adds one last line with their count and ids (`rules.open_backlog_hint`). The source of truth is `rules.required_for`.

- Budget: `max_bytes` in `docs/features/budget.toml` (initially 24000). Any code file under `src/ services/ bin/` whose read pack exceeds it -> red test.
  Headroom < 10% (`features.near_budget`) only produces a warning list (`features check` prints it, tests warn, not red); the largest pack must be <= 85% (`test_largest_pack_leaves_headroom`) -- the global layer (the AGENTS rules section lists titles only, REVIEW_GUIDE, global rules) is in every pack, so trim it before adding.
  Slim down first (move entry-layer detail down, card detail into design); if raising is unavoidable, also write `ceiling_reason` (>= 10 chars), otherwise loading fails.
- Coverage: every code file under `src/ services/ bin/` (.py .js .cjs .mjs .sh, plus scripts under bin/) must match at least one card's paths.
  Files temporarily without a card may only be listed in `docs/features/uncovered.txt`, which may only shrink (entries that are covered / deleted but still listed are also red).
- A `docs/design/` page is <= 8000 bytes; split larger ones (the first page keeps page navigation, continuations are `<name>-<topic>.md`).

## Three gates

| Gate | How it blocks | Fix |
| --- | --- | --- |
| Write gate (Claude / Codex / Qwen) | The edited file matches a card and there is no receipt for the card's current version -> exit 2 | Read the whole card with the Read tool, or `bin/gideon-dev context --files <files…>` |
| Commit gate · receipt hint | Staged code files match cards without receipts -> hint only, ⛔ no block (receipts are checked only before writing) | Same; cards changed in this commit count as read |
| Commit gate · design docs | Code owned by a card changed but neither that card nor any doc in its design list did | Update one; if behaviour truly didn't change add `Docs-Sync: n/a — <reason>` |

Receipt session: hooks use `session_id` from their input; the commit gate takes `GIDEON_SESSION` / `CLAUDE_CODE_SESSION_ID`
from the environment, and if neither exists (a human committing in a terminal) accepts receipts from any session.
When Claude edits a card (post-edit) it counts as having read it, so it isn't blocked by the card it just wrote.

## Commands

```bash
bin/gideon-dev context --files src/gideon/dev/relay.py [--session SID]   # print the full read pack and record receipts (Qwen reads it in one go)
bin/gideon-dev context --files src/gideon/dev/relay.py --list            # list files, bytes, budget only
bin/gideon-dev features check                                            # card format, uncovered files, over budget
bin/gideon-dev features which src/gideon/dev/relay.py                    # which card owns this file
```

## Qwen Code wiring

`.qwen/settings.json` (project level, the directory must be trusted): PreToolUse `write_file|edit|replace|run_shell_command` -> `hook qwen-pre`,
PostToolUse `read_file` -> `hook post-read` (Qwen's read_file uses `absolute_path`), SessionStart -> `hook session-context`.
Input fields mirror Claude's (`session_id`, `tool_name`, `tool_input.file_path` / `command`); exit 2 + stderr = block and give the reason to the model.
Based on the official Qwen Code hooks docs; Qwen Code is not installed locally, so this is **not verified on real hardware** yet; confirm on first use on Friday.

## When adding features

New code file -> add it to an existing card's paths or create a new card; commit only after `bin/gideon-dev features check` is green. Cards contain only navigation and where the criteria live; ⛔ don't move design docs into cards.
