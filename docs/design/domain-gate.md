# Domain coordination gate

> Design decision: the owner talks to a session, but the actual work belongs to Gideon's domain experts. In one case a calendar registration
> reminder almost had the main session (no `--agent`) edit the calendar itself instead of handing it to `gideon-calendar`. Logic in
> `src/gideon/dev/domaingate.py`, wired via `src/gideon/dev/hooks.py::bash_violation`.

## Problem

The "main session only coordinates" gate (`hooks.coord_gate`) only covers **changing in-repo code files**; it can't see the main session
directly running a write capability via `bin/gideon run` or `ssh`-ing to HA/NAS/Rusty/server to change things -- neither writes repo files, so
coord_gate's `CODE_DIRS` check is blind to them. The domain coordination gate closes that gap.

## Rules (`domaingate.violation(cmd, expert, reg=None)`)

Only two command shapes; nothing else belongs here (this isn't a write gate; repo writes are handled by `bashwrite.py`):

1. **`bin/gideon run <capability>`** (`basename` exactly `gideon`; `gideon-dev` in `gideon-dev dispatch run <id>` doesn't count): look up the
   capability's `kind` and `expert` in `config/capabilities.toml`.
   - `kind=read` always passes (status queries are open to everyone).
   - `kind=write`: the calling session must be the capability's `expert`, otherwise blocked with a pointer to `bin/gideon-dev ask <expert>`.
   - Exception: `gideon` (daily butler, `mode=daily`) exists to call registered capabilities for the owner -- its `not_owns` in `experts.toml`
     explicitly excludes "direct SSH / hand-built commands" but calling capabilities is its job, so this exception **applies only to capabilities**.
2. **`ssh <managed host alias> …`**: `domaingate.MACHINE_EXPERT` names four hosts (HA -> `gideon-ha`, NAS -> `gideon-nas`, Rusty ->
   `gideon-hosts`, server -> `gideon-ubuntu`, following the literal domains in each expert's `summary`/`owns`; other machines such as `ubuntu4` /
   `unraid` aren't covered yet). Only remote commands that "look like writes" are blocked: `looks_like_write()` is a regex heuristic (`rm`/`mv`/
   `sed -i`/`systemctl restart`/redirects…, consistent with `bashwrite.py` -- better to miss than to pretend completeness); pure queries (`cat`/
   `systemctl status`/`ha core check`…) pass. The `gideon` exception **doesn't apply to ssh**.

Which expert the calling session is: `hooks.domain_expert_of(data)` -- top level uses `agent_type` (must be a registered id in
`config/experts.toml`, else `None`, i.e. main-session treatment); sub-agents **first trust their own declared `agent_type`** (also must be
registered), and only fall back to the parent's recorded identity for unregistered types (`general-purpose`, missing, misspelled) (`hooks.expert_of`
-> `hooks.note_session_role`, the same role file as `is_dev_session`).

### Why sub-agents can't rely only on the parent's identity

A main session (no `--agent`) used the Agent tool to start a `subagent_type=gideon-dev` sub-agent to ssh to a managed host for on-device
verification and was blocked 3 times -- `hooks.expert_of` looked only at the parent's role for sub-agents, and the main session isn't any expert,
so the sub-agent got main-session treatment and verification had to detour through `ask`. But a sub-agent's hook input `agent_type` is its own
declared type (see "measured hook input" in `docs/design/agent-hook-inputs.md`: `session_id` is the parent's, `agent_type` the sub-agent's), so it
can be trusted.

`hooks.domain_expert_of` is used only by this gate and the expert reading gate (`expertgate.py`), **not** by the main-session coordination gate
(`coord_gate`, code dirs) -- `coord_gate` still calls `is_dev_session`/`expert_of` and deliberately trusts only the parent's role; otherwise a main
session could start a `gideon-dev` sub-agent to change code bypassing dispatch (`tests/test_rules.py::test_subagent_inherits_parent_role` keeps
the two separate).

**Own territory**: in ssh write commands, `services/<dir>` paths that all belong to services in services.toml with owner = the session's expert and
host = that machine (`_`=`-`), or that hit `EXPERT_DEVICES` (android -> `adb`) -> allowed; touching other service dirs or naming none -> still
judged by whole-machine ownership.

## Dev sessions are exempt entirely

After computing `domain_expert_of(data)`, `hooks.bash_violation` first checks for `DEV_AGENT` and skips the gate. On-device verification of new
capabilities and ops such as deploy apply are `gideon-dev`'s job (DoD item 3 in `REVIEW_GUIDE.md` and the closing discipline require real runs),
so the gate must not block the dev flow. `domaingate.py` doesn't re-check -- callers have already excluded dev sessions.

## Wiring: all three CLIs (unlike coord_gate's CODE_DIRS)

`hooks.bash_violation(cmd, cwd, data)` takes `data`; `pre-bash` (Claude), `codex-pre` and `qwen-pre` pass the hook input through. Codex / Qwen hook
input never has `agent_type`, so `expert_of` always returns `None` for them -- main-session treatment, no exception (unlike `coord_gate`'s
deliberate handling, this gate's acceptance criteria require all three CLIs). With `data is None` (tests calling `bash_violation(cmd)` directly) the
gate is skipped, leaving other gates' tests unaffected.

The registry is read only for `gideon run` / ssh write segments; unreadable = block; a crashing gate doesn't stop the write gate: `hook-gate-errors.md`.

Block messages carry no `⛔` of their own (same style as other `bash_violation` returns); the caller wraps them as `⛔ Gideon 钩子拦截:{why}。……` (hook blocked); the
message has the fixed prefix `Gideon 协调闸:` (coordination gate) so `denyledger.GATES` recognizes the separate `domain-coord` gate (ledger escalation / automatic gap
items share the same mechanism).

## Limits (best effort, not complete)

- `capability_id` only recognizes the literal `bin/gideon run <capability>`; equivalents such as `gideon-python -m gideon.cli run <capability>` aren't recognized.
- `looks_like_write` is a regex, not a shell parser; deliberately obfuscated writes (verbs in variables then `eval`) get through -- the gate catches
  mistakes in normal use, not determined bypasses.
- `MACHINE_EXPERT` has four entries; new machines / ownership change the table, not the logic.
- Segmentation (`statements`) tokenizes with `shlex.shlex(..., punctuation_chars=True)`, respecting quotes and recognizing `&&`/`;`/`|` without
  spaces (a regex over the raw string split `&&` inside quotes such as `ssh nas 'cd /x && rm y'`; `shlex.split` misses `a&&b`), but it is still
  tokenizing, not parsing shell -- `$(…)` substitution and backticks get no special handling and are judged literally.

## Tests

`tests/test_domaingate.py` (pure functions, fake `Registry`): read / write capabilities, main / expert sessions / the `gideon` exception, ssh reads
and writes, segmentation (`&&` after an unrelated command, `&&` inside quotes, operators without spaces), unregistered capabilities / unknown hosts
not blocked. `tests/test_rules.py` adds real end-to-end hooks (`pre-bash`/`codex-pre`/`qwen-pre` running `_main` against the real `config/`): main
session `run calendar.create_event` blocked, a `gideon-calendar` session allowed, a `gideon-ha` session running another expert's write capability
blocked, dev sessions unaffected, ssh reads / writes to HA. `domain_expert_of` unit tests + sub-agent end-to-end cases: a `gideon-dev` sub-agent of
the main session may run non-read-only commands on managed hosts; other experts' sub-agents are judged by their own domain; `general-purpose`
sub-agents of dev sessions inherit the parent identity; `coord_gate` is unaffected -- `test_subagent_inherits_parent_role` stays red/green as before.
