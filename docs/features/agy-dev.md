+++
id = "agy-dev"
title = "agy dev sessions (agy engine for dispatch / relay / ask)"
summary = "auto follows the engine_prefs.toml windows (inside: claude→agy→codex; after: agy→codex); agy -p --agent starts a session, --conversation resumes, a quota hit switches legs; ask / relay accept --engine agy."
expert = "gideon-dev"
paths = ["src/gideon/dev/agydev.py"]
design = ["docs/design/agy-dev.md", "docs/design/agy-dev-ops.md"]
tests = ["tests/test_agy_dev.py"]
+++
- `AgySession`: `-p` with its value must be last; resume passes `--conversation <id>` and still `--agent` (hooks identify by the parent argv); model names carry their tier, ⛔ no `--effort`; env drops `ANTIGRAVITY_*` / keys and sets the headless mark.
- State is read from this round's output only (`run_started` / agy json / `run_ended`): no `run_ended` = ACTIVE (judged first), rc 0 + an answer = ENDED, quota = LIMITED (round wrap-up + "Resets in"), Claude/GPT group used up = continue on gemini; the session SQLite DB is ⛔ not parsed, only its mtime.
- `AgySessionAuth`: pick / quota hit / wrap-up only via the pool flow (`agents/poolagy.AgyTicket`), a quota hit records a `Leg`; a pool error counts as no slot; `release()` when done.
- Switching legs: under auto, `Relay.leg_switch_s` makes relay return `LEG…` (first round with no slot returns `LEG_RC`); verified first (`_leg_outcome`: no switch if the item is done / blocked), then `_dispatch` adds it to `skip` and takes the next; explicit agy still sleeps and waits. Gate health `hooks_problem` (re-checked by relay every round).
- Pool unreachable (`parse` returns unknown): `_classify` reports a FATAL candidate (`pool_unknown`), not straight TRANSIENT, so relay's `UNKNOWN_FATAL_MAX` count applies.
- `_classify` asks the pool once per failed round (`poolclient.settled`, key = original text + this round's anchor, pool_unknown not cached): the 60 s limit sleep no longer re-asks each beat.
- Dev identity of a domain expert's agy session: accepted only if `--agent` matches the expert in the dev credential (engine=agy) (`hooks._agy_cred`).
