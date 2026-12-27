# agy development sessions (the agy engine of dispatch / relay / ask)

agy is the primary engine after Claude is retired at month end; until the Claude priority window ends (`[claude_first].until`
in `config/engine_prefs.toml`) Claude is preferred, then it reverts by itself to agy + codex_a / codex_b. dispatch / ask /
relay plug it into the same slot as codex (`Relay.codex` + account object, `codex-dev.md`), ⛔ no second mechanism.

## Existing options evaluated

- (1) agy's own `-p --output-format json` / `--conversation` resume / `--log-file` (official); (2) `agy acp` (ACP over stdio,
  needs a client); (3) parsing protobuf steps in the session SQLite. Maintenance: (1) follows agy upgrades; license: agy is
  installed locally; security: the Google login stays on that machine, ⛔ credential files are never copied / read.
- Conclusion: use (1); the session DB only gives mtime as "recent activity", ⛔ no protobuf parsing (undocumented).

## Choosing an engine (`devengine.choose`, the only place)

- `--engine auto|agy|codex|claude` (CLI; default env `GIDEON_DEV_ENGINE`, then auto; Python `Dispatcher` / `ask()` default to
  claude, so old callers such as `gateway.say` are unchanged).
- auto order comes from `config/engine_prefs.toml` (`agents/enginepref.py`; window `until` and per-tier order, the only source),
  segmented by `devengine.order_for`:
  - **inside the window**: `claude → agy → codex` (ops items `claude → agy`); Claude unavailable / out of quota → `agy → codex`;
  - **after it**: `agy → codex → claude` (ops `agy → claude`); Claude and the primary codex account are retired by the
    **pool** (`registry_set_retire`; Gideon keeps no retirement table), leaving agy + `codex_a` / `codex_b`.
- Claude weekly quota is only recorded in `engine_choice` facts, ⛔ not a criterion; if all claude accounts are cooling, auto
  is not blocked while agy / codex work (`needs_claude`).
- Tier `agy.dev` (current value in `models show`, editable in the model panel, `model-panel.md`), else `agy.default`. Model
  names carry their level, so ⛔ no `--effort`.

## How it starts (`agydev.AgySession`)

- First round `agy --output-format json --log-file <session dir>/agy-run-NNN.log --agent <expert> --model <tier>
  --dangerously-skip-permissions -p <prompt>`; resumes add `--conversation <id>`. `-p` with its value must come last; resumes
  pass `--agent` too (hooks identify it from the parent argv, `agyproc`). `--dangerously-skip-permissions` is the headless way
  (only tool permission prompts are skipped; the system blocklist still applies) and the PreToolUse gate in `.agents/hooks.json`
  still runs. Gate OK = `agydev.hooks_problem` empty: file exists, is JSON, has an enabled all-tools PreToolUse group whose
  whole command runs `…/bin/gideon-dev hook agy-pre`; checked again after the account wait. Not OK → auto moves to the next
  engine (claude only if codex cannot start either, stated in why); relay rechecks before each resume and writes blocked.
- env: drop inherited `ANTIGRAVITY_*` / `CODEX_*` / `GIDEON_SESSION` / `GEMINI_API_KEY`, set `GIDEON_AGY_HEADLESS=1`; the
  pool slot's env is layered on via `relay.apply_env` (empty value = remove the key).
- agy issues the session id: `conversation_id` in the stdout JSON, else "Created conversation <id>" in `--log-file`; stored in
  `agy.json`. The relay session id is still our uuid (`relay done --session` / `GIDEON_DISPATCH_SESSION` stay aligned).
- Identity: gideon-dev by `--agent gideon-dev`; a domain expert's session id does not match `DEV_ENV`, so dispatch issues a
  dev credential (`devcred`, engine=agy), accepted by `hooks.dev_expert_of` only if `--agent` matches the credential's expert
  and engine=agy (`_agy_cred`).

## State detection (`agydev.session_state`)

- This round's output is authoritative: `run_round` writes `gideon.run_started`, merges agy stdout + stderr, and adds
  `gideon.run_ended` (rc) on exit.
- No `run_ended` = ACTIVE (checked first, ⛔ no ending / quota verdict from half output); after it, the session DB or
  `brain/<id>` moving again (>30 s) = resumed interactively outside, also ACTIVE.
- rc 0 + non-failed `status` + a `response` = ENDED (reports ok to the pool; rc 0 with no output is not ENDED, transient).
  Failures use the pool's classification (`agents.agy.parse` → `classify_output` / `classify_text`; unreachable = unknown →
  TRANSIENT): quota (`RESOURCE_EXHAUSTED` / 429 / quota reached) = LIMITED, lifted at round end + "Resets in 9h42m31s";
  auth = AUTH; context overflow / unknown model = FATAL; else TRANSIENT. Echoed Google API keys are masked (`run-NNN.json` is
  created 0600 and masked in place after the run).
- Session file = `<GIDEON_AGY_HOME or ~/.gemini/antigravity-cli>/conversations/<id>.db`; uuid = mtime+size of .db / -wal + agy's
  last output line this round (⛔ not counting our marker line, or every round "progresses"; an interactive resume changes the
  uuid and relay yields); idleness from the mtime of .db / -wal / `brain/<id>`.

## Accounts (`agydev.AgySessionAuth`, same interface as `SessionAuth`)

- Before each round a pool flow ticket (`poolagy.AgyTicket`, order `agy.dev` → `agy.default`); wait → None, remember the
  earliest recovery (`next_free_at`). Pool error = no slot (⛔ no bypass); ⛔ no local /usage reads or cooldowns.
- Quota `limited` → `flow_report limited` (the pool cools the slot and may hand a new ticket) + `Leg.fallback`; no new one →
  use the pool's recovery time (⛔ not pinned to the exhausted slot's); each successful round → `ok` + `Leg.restored`; close /
  preflight / ask `release()` unused tickets. All four machines share one Google account: ⛔ no host switching (`agy-leg.md`).
- **Only a model group exhausted** (agy says "Third-party quota reached. Please switch to Gemini models…" = the Claude / GPT
  group is gone, Gemini remains) → `limit_type=agy-model`: relay switches to `fallback_model` (dispatch sets `agy.default` =
  gemini) and resumes the same `--conversation` at once, ask retries with it; ⛔ no pool cooldown / leg switch. The new model is
  kept in `agy.json`; hitting it again on gemini = ordinary quota. Pool `pick("agy")` looks only at the Gemini group.

## Leg switch (quota hit under auto)

- Under auto, when `devengine.can_leg_switch` (an unskipped, unretired engine follows in the order) dispatch sets
  `Relay.leg_switch_s = LEG_SWITCH_S` (20 min): a longer quota / no-slot wait → relay returns `LEG…`; first round without a slot
  or limited → `LEG_RC`. `_dispatch` adds it to `skip`, records `leg_switch` and continues the item on the next engine with
  `LEG_NOTE` (⛔ never redo side effects). The last engine just sleeps; the next item picks the first tier again.
- Verify before switching (`_leg_outcome`): verified → close; item no longer open / doing (done / block written before the
  quota hit, fix round) → park / self-heal by the result, ⛔ not handed to the next engine. agy hitting quota / auth before
  even creating the session DB → `_first_run_agy` reports and switches or leaves `fault`. `LEG_RC = -1005` (⛔ outside the
  -1…-64 signal codes).
- `--engine agy` / ops items (writes may have run): no switch, sleep until recovery. agy killed by SIGILL ⛔ does not use the
  codex binary self-heal.

## ask / relay CLI, anti-bypass, measurements

See `agy-dev-ops.md`.

## Truth and derivation

- Session state: this round's stdout JSON + stderr (`run-NNN.json`), id from agy's output; accounts / quota: pool
  `pool.pick("agy")` each round (⛔ no cache); who did it: `engine_choice` / `leg_switch` in `events.jsonl`.
- Recovery time = round start + "Resets in XhYmZs" (⛔ no fixed hours); models = tiers `agy.dev` / `agy.default` (NAS tier
  table); segmented order only in `devengine.order_for` (from `engine_prefs.toml`).
