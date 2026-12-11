# Agent call-site registry: code first, agent as fallback

## Background

Design decision: the most basic and hardest gideon-dev gate -- solve needs with code wherever possible, use an agent only when code can't,
and even then wrap the agent in hard gates. Previously `workflow.code-over-prose` was only `enforcement = "judgment"` (a written reminder),
and the machine gate `safety.agent-via-runner` only covers "goes through the unified entry with rotation / three tiers", not "should this
step use an agent, how is its output validated, what's the fallback". This makes the latter a machine gate too.

## What is registered, where

`config/agent_uses.toml`: an `[[use]]` table, one entry per call site -- a file calling `gideon.agents.runner.run_agent` (or a legacy file that
bypasses the runner but still hands a whole flow to an agent rather than starting a dev session; currently only `alex_agent.py`). Fields:

| Field | Meaning |
| --- | --- |
| `id` | Unique id referenced by the `Agent-Use: <id>` commit trailer |
| `file` | File containing the call site (repo-relative), one entry per site |
| `code_part` | Which function / section is deterministic and what the code already does |
| `agent_part` | The single step handed to the model: what the agent is asked to do |
| `why_not_code` | Why this step can't be deterministic code |
| `output_check` | How code validates the model output |
| `fallback` | What happens when all three tiers fail |

All required; any field shorter than `agentuse.MIN_FIELD_CHARS` (10 chars) after trimming is boilerplate and red (`agentuse.field_problems`).

## How the scanner finds call sites (`src/gideon/dev/agentuse.py`)

`call_sites(root)`: AST scan of `.py` files under `src/` and `services/` (excluding `tests/`, `test_*.py`, `conftest.py` and the `agents/`
definitions themselves) for `Call` nodes whose name contains `run_agent` -- the same idea as `tests/test_agent_gate.py::python_spawns`
recognizing claude/codex subprocesses, covering three shapes:

- Direct: `run_agent(task)`
- Injected alias: `run_agent_fn(task)` (as in `review.py`, so tests can inject a fake backend)
- Module prefix: `AR.run_agent(task)` (as in `cli.py`)

Unioned with `DIRECT_BYPASS_FILES` (currently only `alex_agent.py`): it was justified separately in `tests/test_agent_gate.py::ALLOW` for
bypassing the runner, but it still hands a whole flow (account switching, ADB actions, completion) to an agent, so this gate covers it too --
the two gates address different questions ("through the unified entry?" vs. "should an agent be used, how is output checked").

`call_sites_in_text(text)` is the same detector over text instead of a file, used by `commitgate.py` to tell whether a commit adds the first
call site to a file (below).

## Two machine gates

1. **`tests/test_agent_uses.py`** (runs `agentuse.problems(root)`):
   - A call-site file with no entry pointing at it -> red, listing the file.
   - An entry pointing at a missing file, or a file where the scanner no longer finds a call site (stale entry) -> red, asking to delete it.
   - Any required field too short / empty -> red.
   - The same file registered twice -> red.

2. **`commitgate.agent_use_problems`** (commit-msg hook, `src/gideon/dev/commitgate.py`):
   - `new_agent_use_files(root, changes)`: for staged `.py` files with status A/M, run `call_sites_in_text` on `git show :path` (staged) and
     `git show HEAD:path` (last commit) -- call sites in the staged version but not in HEAD are new.
   - New call sites require a line `Agent-Use: <id>` in the commit message, where `<id>` is registered in `config/agent_uses.toml` with a
     matching `file` and valid fields (reusing `field_problems`).
   - **⛔ No `n/a` escape hatch** -- unlike `Tests: n/a — reason` / `Docs-Sync: n/a — reason`, whose "not needed" is an objective fact, this gate
     asks "can this step be code", a judgment that must actually be made, with no lazy exit.
   - Only new call sites are detected, not later edits to registered ones; those need no re-claim as long as the entry stays accurate
     (accuracy is backstopped by `test_agent_uses.py`).

## Who may edit the registry

Entries resolve `file` -> feature card -> expert; domain sessions register their own call sites / cloud_first; rules, problem and tests in `agent-use-owner.md`.

## dev-review also asks

The adversarial review prompt in `src/gideon/dev/review.py` adds: if the diff adds agent-calling code, consider whether the step could be
deterministic code and report it as a `finding` if so. This is the soft layer (the model may miss it); the two machine gates do the blocking.

## Current registrations

The count is whatever `config/agent_uses.toml` holds (⛔ don't copy the list here). In the first batch reviewed, `alex_agent.py` was the only
"whole flow handed to an agent"; the check-in flow now runs first and only calls the supervisor on failure
(`knowledge/gideon-android/alex-agent-already-code-first.md`).

## Pitfalls

- When adding call sites, any variable / function name containing the `run_agent` substring (even an alias) is scanned automatically;
  conversely, a different name (e.g. temporarily renaming `run_agent_fn` to `backend`) hides it and the registry drifts from the code --
  the stale-entry check catches "registered but not found", not "code renamed to something without run_agent but still calling"; confirm
  such renames with `git grep agents.runner`.

## Model call-order hard gate

Design decision: every agent use goes Qwen -> Codex -> Claude. The registry above covers runner calls; this section covers code that **bypasses
the runner and calls local Qwen directly** (`LocalLLM` / `local_llm` / `make_client` / `llm.chat(...)` / `make_llm` / `llm_factory`).
- Scanner `src/gideon/dev/chainuse.py`; registry `config/chain_exceptions.toml`; test `tests/test_chainuse.py`; commit gate `commitgate.chain_problems` (⛔ no n/a).
  Domain sessions may only register cloud_first for their own files (`agent-use-owner.md`).
- The chain implementation itself (runner / qwen_tools / llm.py) is exempt; other files must register. Registrations are only `qwen_first` (direct
  Qwen to run Gideon's tool loop; family content is not special-cased) and **must** set `system_fallback` (the file that degrades to Codex -> Claude
  when Qwen is busy, really calling run_agent).
- **Order exception `cloud_first`**: orders that move Qwen later must be registered. The scanner's `demoted_orders` recognizes tuples / lists
  in source made only of qwen / codex / claude, containing qwen not in first place; each such file registers `kind = "cloud_first"` with `chain`
  (identical to the source tuple) and `approved` (Alex's dated quote 「…」 and scope); mismatched order / Qwen removed / no approval / code reverted ->
  red, and the commit gate blocks newly appearing degraded orders too. Chains with only codex / claude and no qwen (review, fix sessions) are
  out of scope. Current example: the network-scan re-review in `services/home_network_monitor/triage.py`. (A system-bot exception was withdrawn
  in favour of Qwen -> Codex -> Claude escalation; locked by `test_chainuse.py::test_system_bot_order_is_qwen_first_again`.)
- Chat queueing: `LocalLLM.chat(queue_max_s=)` is passed per request (the server header `X-Qwen-Max-Queue-S` can only shorten its 10 s cap, not
  extend it); longer queueing retries client-side per Retry-After; the Feishu bot uses 100 s. On timeout every thread degrades to Codex -> Claude
  (`fallback.cloud_answer`).
