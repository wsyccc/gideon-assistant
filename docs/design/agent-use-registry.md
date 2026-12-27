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
| Field | Meaning |
| --- | --- |
| `id` | unique id, referenced by the commit trailer `Agent-Use: <id>` |
| `file` | file containing the call site (repo-relative), one entry per place |
| `code_part` | which function / part is deterministic and what the code already does |
| `agent_part` | the single step handed to the model, what exactly the agent is asked to do |
| `why_not_code` | why this step cannot be deterministic code |
| `output_check` | how code validates the model output |
| `fallback` | what happens when all three agent tiers fail |
| `label` / `level` | display name and tier (`model-panel.md`) |

All required; any field shorter than `agentuse.MIN_FIELD_CHARS` (10 characters) after trim counts as boilerplate and is red (`agentuse.field_problems`).

## How the scanner finds call sites (`src/gideon/dev/agentuse.py`)

`call_sites(root)`: AST-scans `.py` under `src/` and `services/` (excluding `tests/`, `test_*.py`, `conftest.py` and
the definition files in `agents/` itself) for `Call` nodes whose callee name contains `run_agent` — the same idea
`tests/test_agent_gate.py::python_spawns` uses to recognize claude/codex subprocesses. It covers three spellings:

- direct: `run_agent(task)`
- injected alias: `run_agent_fn(task)` (as in `review.py`, so tests can inject a fake backend)
- module prefix: `AR.run_agent(task)` (as in `cli.py`)

Plus `DIRECT_BYPASS_FILES` (currently only `alex_agent.py`): it already justified bypassing the runner in
`tests/test_agent_gate.py::ALLOW`, but it still hands the whole flow (account switching, ADB operation, when it counts as done)
to an agent, so this gate must cover it too — the two gates answer different questions ("does it go through the unified entry" vs. "should it use an agent,
how is the output validated"), and one file may be handled by both.

`call_sites_in_text(text)` is the same detector over a text instead of a disk file, used by `commitgate.py` to decide
"is this commit the first to add a call to this file" (below).

## Two machine gates

1. **`tests/test_agent_uses.py`** (runs `agentuse.problems(root)`):
   - a call-site file with no registry entry → red, lists the files.
   - an entry whose file is gone, or where the scanner finds no call site any more ("stale entry") → red,
     asks to delete it.
   - any required field too short / empty → red.
   - the same file registered twice → red.

2. **`commitgate.agent_use_problems`** (commit-msg hook, `src/gideon/dev/commitgate.py`):
   - `new_agent_use_files(root, changes)`: for staged `.py` files with status A/M, run `call_sites_in_text` on `git show :path` (staged)
     and `git show HEAD:path` (last commit) — a call site in the staged version but not in HEAD is "added this time".
   - With a new call site, the commit message must have a line `Agent-Use: <id>`, where `<id>` is registered in `config/agent_uses.toml`,
     its `file` matches the file with the new call site, and the fields are valid (reuses `field_problems`).
   - **⛔ No `n/a` escape** — unlike `Tests: n/a — reason` and `Docs-Sync: n/a — reason`: "not needed" there is an objective fact
     (a comment-only change needs no test), while this gate asks "could this step be code", a judgement that must really be thought through,
     with no exit for "didn't feel like it".
   - Only additions are detected (file goes from "no call" to "calls"), not later small changes to registered sites — those need no
     re-claim as long as the entry stays accurate (`test_agent_uses.py` backstops that).

## Who may change the registry

Entry ownership is `file` → feature card → expert; domain sessions register their own call sites / cloud_first; criterion, failure mode and tests in `agent-use-owner.md`.

## dev-review checks it too

The adversarial review prompt in `src/gideon/dev/review.py` has one more rule: if the diff adds code calling an agent, consider whether that step
could be deterministic code, and if so report it as a `finding`. This is the "soft" layer (the model may miss it); what actually blocks commits
is the two machine gates above.

## Current entries

The count is whatever `config/agent_uses.toml` holds (⛔ do not copy the list here). In the first batch audited, `alex_agent.py` was the only one handing
"a whole flow to an agent"; the check-in flow now runs directly first and calls the supervisor only on failure (`knowledge/gideon-android/alex-agent-already-code-first.md`).

## Pitfalls

- A new call site is picked up as long as the variable / function name used in the `run_agent` call (even an alias) contains the substring
  `run_agent`; no extra declaration. Conversely, another name (say `run_agent_fn` temporarily renamed `backend`) is invisible to the scanner,
  so registry and code drift — the stale-entry check in `test_agent_uses.py` catches "registered but not scanned",
  not "code quietly uses a name without run_agent and still calls"; after such a rename, confirm by hand with `git grep agents.runner`.

## Hard gate on model call order

Rule: wherever an agent is used, the order is Qwen → Codex → Claude. The registry above covers "goes through the runner"; this section covers code that **bypasses the runner
and talks to local Qwen directly** (`LocalLLM` / `local_llm` / `make_client` / `llm.chat(...)` / `make_llm` / `llm_factory`).
- Scanner `src/gideon/dev/chainuse.py`; registry `config/chain_exceptions.toml`; test `tests/test_chainuse.py`; commit gate `commitgate.chain_problems` (⛔ no n/a).
  Domain sessions may only register cloud_first for their own files (`agent-use-owner.md`).
- The chain's own implementation (runner / qwen_tools / llm.py) does not count; every other file must register. Registration accepts only `qwen_first` (direct Qwen to run the Gideon tool loop; family content is no longer special) and **must** state `system_fallback` (files that drop to Codex→Claude when Qwen is busy must really call run_agent).
- **Order exception `cloud_first`**: any order that demotes Qwen must be registered. The scanner `demoted_orders` recognizes source tuples / lists made only of qwen / codex / agy / claude that contain qwen not in first place; each such file registers `kind = "cloud_first"` with `chain` (verbatim equal to the source tuple) and `approved` ("Alex YYYY-MM-DD", the owner's words inside 「…」, and the scope written as "只用在 …" = "only used in …"; see `approved_problem`); order mismatch / Qwen removed / no approval / code reverted → red, and the commit gate blocks newly appearing demoted orders too. codex/claude-only chains without qwen (review, fix sessions) are out of scope. One current case: network patrol re-check `services/home_network_monitor/triage.py`. (The system-bot thread exception was withdrawn: back to step-by-step Qwen → Codex → Claude, locked by `test_chainuse.py::test_system_bot_order_is_qwen_first_again`.)
- Chat queueing: `LocalLLM.chat(queue_max_s=)` is passed per request (the server's `X-Qwen-Max-Queue-S` header can only shorten its 10s cap, not lengthen it);
  longer queueing is client retry per Retry-After; the feishu bot uses 100s. After timeout all threads drop to Codex→Claude (`fallback.cloud_answer`).
