# agy development sessions: ask / relay entries, anti-bypass, measurements

Main doc `docs/design/agy-dev.md` (startup, state, accounts, leg switch, options, truth, derivation); this is its second half.

## ask / relay CLI

- `bin/gideon-dev ask <expert> --task-file F --engine auto|agy|claude`: auto is segmented by `devengine.order_for(ops=True)`
  (Claude priority window `config/engine_prefs.toml`, `agents/enginepref.py`): inside the window claude first (falls back to agy
  if it did no work and tools are not restricted), after it agy first again (claude only if agy did no work). "No work" = agy
  result `num_turns` ≤ 1 (unreadable counts as worked), or claude not installed / no account / all cooling / process never
  started (once started ⛔ no cross-engine rerun); a failure / timeout after real work ⛔ is not rerun on the other. A restricted
  tool set (`tools`) → claude only. The outer dev credential ⛔ is not passed into the consult session. A timeout also kills the
  tool subprocesses agy started (`agydev.run_tree`); hitting the Claude/GPT model-group quota after real work ⛔ does not cool
  the pool slot (the gemini group may remain).
- `bin/gideon-dev relay start --engine agy [--session <agy id>]`: watches one agy session (id default
  `ANTIGRAVITY_CONVERSATION_ID`), resumes with `agy --conversation`; no account object (local login), on quota it sleeps until
  "Resets in". Directory gate not OK (`hooks_problem`) → refused (resumes carry `--dangerously-skip-permissions`, so no hooks =
  no gate). Besides relay.lock it locks per agy session id, `relay/<id>/agy-conv.lock`: dispatch (directory by dispatch uuid)
  and a manual watch of the same session exclude each other. A restarted watch continues numbering after the largest `run-NNN`
  (⛔ never overwriting). Taking over an interactive session there is no round output, so it can only nudge on idle and cannot
  recognise a quota hit.

## Agent fallback / anti-bypass

- agy cannot start → session not up, recorded unverified (like claude / codex); under auto no slot / quota → leg switch;
  nothing works → claude.
- `tests/test_agent_gate.py`: locating agent executables by name (`which("agy", …)` / `shutil.which("claude")`) also counts as
  bypass; `agydev.py` and the runner backends (`agents/agy.py` / `claude.py` / `codex.py`) are in ALLOW.
- Domain expert agy sessions: besides `--agent` the hook needs dispatch's one-time dev credential with engine=agy and a matching
  expert (`hooks._agy_cred`); an interactive `agy --agent gideon-ha` is not a dev session. An engine=agy credential is accepted
  only for a native agy session: `claude -p` / `codex` started by its tool subprocesses get the same env and ⛔ cannot borrow it;
  with a broken registry gideon-dev is still accepted, domain experts are treated strictly as unrecognized.

## What may change / what to do on errors

- agy changing json result fields / error texts / session DB location: the samples in `tests/test_agy_dev.py` follow real
  output of agy 1.5.30; after an upgrade, first run `agy --output-format json --log-file … -p hi` in a temp dir outside the repo
  and compare; undecidable = ACTIVE / TRANSIENT (with a backoff cap).
- The `status` value on success has not been observed: only "not a failure + has a response" is accepted.

## Observed on a quota hit (agy 1.5.30)

`agy --output-format json --log-file … -p "say hi"` → rc 3; stdout result JSON has `conversation_id`, `status=ERROR`,
`error=…Resets in 9h42m31s.`, `finished_reason=error`; stderr `AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429,…}`;
the log has "Created conversation <id>"; the session DB gains `<id>.db`.
