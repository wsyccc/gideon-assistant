# Exceptions in hook gates: only the crashing gate is skipped

> Wiring `src/gideon/dev/hooks.py::bash_violation`; registry conversion `src/gideon/config.py::load` (`SHAPE_ERRORS`); the two gates that read the
> registry: `domaingate.py` (`domain-gate.md`) and `expertgate.py` (`expert-gate.md`).

## Problem

Shell events (Claude `pre-bash`, `codex-pre`, `qwen-pre`, agy `agy-pre` run_command) first pass `bash_violation` (forbidden-command / shell
discipline / domain coordination / expert reading gates), then `bash_pre_write` (rules write gate / main-session gate / domain dev gate). The hook
entry `hooks.main` follows "if the hook itself crashes -> allow and log to errors.log" (never lock people out).

With a registry that is valid TOML but has wrong field types (`expert = 3`, capability `runs_on = 3`, machine `probe_ports = ["x"]`, expert
`id = 3`), the full `C.load` in the domain / reading gates raised bare TypeError / AttributeError / ValueError (not the ConfigError hooks
expect), bubbling up to `hooks.main` and failing open for the whole command -- **the independent write gates after it never ran**:

- a dispatched domain dev session's `bin/gideon run …; cp x .claude/settings.json` or `ssh nas 'rm …'; cp …` was allowed;
- with type errors in capability / machine registries, the reading gate read the registry for every command, so even a plain
  `cp x .claude/settings.json` by a domain dev session was allowed.

`dev_expert_of`'s strict fallback (unreadable registry -> unknown expert) was fine (`load_experts` already converts shape errors to ConfigError);
the hole was an earlier gate's exception short-circuiting the write gates.

## Rules

1. **A broken registry is always ConfigError**: `config.load` converts `SHAPE_ERRORS` (TypeError / LookupError / AttributeError / ValueError /
   ArithmeticError (`probe_ports = [inf]`) / RecursionError / re.error) into ConfigError (⛔ no repr of values -- deep nesting would overflow);
   `_read` converts file-read OSErrors (permissions / directories) and bare ValueErrors during parsing (integers beyond the int conversion digit
   limit; the `load_experts` identity path uses it too). `validate` first checks types against dataclass annotations (`config.type_problems`: str /
   bool / tuple[str, ...] / tuple[int, ...] / int | None) before construction, ⛔ without coercing via `bool()` / `int()` (`can_invoke = "false"`
   would become True), and array fields must be arrays (`_tup`; ⛔ `tuple("x")` splits into characters) -- `ssh = ["nas"]` used to construct
   fine while the gate's string matching failed to recognize the managed host (silently allowing cross-domain ssh changes); now it's ConfigError.
2. **Read the registry only for segments that need it**: the domain gate checks who owns a `gideon run` capability and which managed host an ssh
   **change** targets; ssh bookkeeping (`ssh_writes`) only looks at change segments; the reading gate reads only for `gideon run` / ssh segments,
   first deciding specialist status from the expert registry (`load_experts`) and skipping the full registry for non-specialists (e.g. the daily
   butler). One read per call. Plain commands, read-only ssh and interactive main-session ssh (`allow_ssh`, already allowed) don't depend on it.
3. **Errors while judging -> block** (`hooks._domain_gates`): ConfigError -> `hooks.REGISTRY_BROKEN_WHY` ("registry unreadable", with the fix:
   check `bin/gideon-dev gen` output; domain dev sessions only change their own entries); other exceptions (malformed service registrations
   crashing the "own territory" check, card read errors) -> `hooks.GATE_CRASH_WHY` ("undecidable", ⛔ not described as a broken registry, ⛔ not
   treated as "not blocked"); both prefixed `Gideon coordination gate:` (counted as domain-coord in the deny ledger). Any exception in interactive
   main-session ssh bookkeeping is only logged to errors.log, and `gideon run` in the same command is still judged. With an unreadable expert
   registry, sessions declaring an `agent_type` can't be identified (the reading gate can't apply), so touching `gideon run` / ssh
   (`DG.touches_domain`) is blocked too; top-level `--agent gideon-dev` and sessions without agent_type are unaffected. Any exception reading
   identity from the expert registry -> `_expert_ids` is the empty set (strict).
4. **A crash in the forbidden-command / shell discipline gates skips only them**: `bash_violation` is wrapped; unexpected exceptions are logged to
   errors.log and return an empty string, and the caller continues to the write gates. The "hook crash fails open" principle stands, narrowed from
   "the whole command" to "the crashing gate"; a crash in the write gates themselves still fails open at the entry point.

## A dispatch worktree stuck on a rebase conflict

`hookrecovery` loads before the write-gate modules. When an in-repo import raises `SyntaxError`, the block text shows file, line and how to recover.
Pre-hooks still allow a single `git status`, `git diff`, `git rebase --abort` / `--continue`, `backlog block` or `relay block`, so the state can be
inspected, the rebase aborted or continued, or the blocker recorded. Other pre-write operations and compound shell commands stay blocked. agy uses a
native JSON decision. `git restore --ours` / `--theirs` may take one side of the failing file back in this worktree; once it parses, edit and stage
through the normal write gates. `relay block` persists through a lightweight state module and `backlog block` needs neither the hooks nor the relay
engine. After recovery the next hook call loads the write gates again.

Dispatch on the server counts finished rounds. After three resumes in a row without tool progress, or three rounds leaving the same Python rebase
conflict, relay writes blocked and stops resuming. Progress is judged by the tool results new to each round; reply updates and UUID changes alone
don't count. Git conflicts are judged by the worktree's rebase state, unmerged Python files and the actual diff; progress restarts the count.
After checking the branch belongs to this item, dispatch self-heal runs `git rebase --abort` in the separate worktree, and redispatches only once the
original branch, original commit and absence of the conflict are read back. Automatic abort is only triggered by relay's stop: it needs the session
lock, the item still open, the same stop point, no replayed commits or ignored files that would be overwritten, and a worktree and index matching
Git's `AUTO_MERGE`. One attempt per original commit and upstream. With existing resolutions, a failed recovery or the same conflict again, the
worktree and park are kept for the main session.

## Limits

- `gideon run` is recognized with the domain gate's word heuristic (`domaingate.capability_id`: any word with basename `gideon` followed by `run`),
  so a mere `echo bin/gideon run x` counts. With a healthy registry this only affects write capabilities (existing behaviour); with an unreadable
  registry such commands are blocked by rule 3 until it's fixed. ⛔ Narrowing to "command position only" would miss unquoted `echo $(bin/gideon run …)`.

## Tests

- `tests/test_devmode.py`: 5 kinds of type-broken registries × 3 commands × pre-bash / codex-pre / qwen-pre, plus pre-write, through the real
  `hooks.main` (`_main` can't see fail-open); with an unreadable registry: ask-session `gideon run` / ssh changes / expert read-only ssh blocked,
  plain commands and read-only ssh without an expert identity allowed, interactive main-session ssh allowed with the error logged while
  `gideon run` in the same command is still blocked; with shellgate crashing, domain dev sessions are still blocked from writing gate files and `echo` passes.
- `tests/test_agy_hooks.py`: same for agy domain dev sessions. `tests/test_domaingate.py` / `tests/test_expertgate.py`: commands not touching
  capabilities / ssh don't read the registry, and when a read is needed an unreadable registry raises ConfigError; crashes while judging block,
  bookkeeping crashes don't propagate, unknown identity blocks.

## Measured

Via the real entry `bin/gideon-dev hook` with `GIDEON_CONFIG_DIR` pointing to a broken registry copy: with the old code 9 of 14 cases returned rc=0; with the new code all return rc=2.
