# Codex hook trust: why trust is not written automatically + evidence (continues `codex-hook-trust-mechanism.md`)

## Why there is no "deploy apply writes trust automatically"

Appending `[hooks.state."…"] trusted_hash = "…"` to `~/.codex/config.toml` was blocked by **the tool-call guardrail of the
Claude Code session performing it** ("Security Weaken") — even when the target was an isolated test `config.toml` under
`/tmp` containing only a minimal `trust_level = "trusted"` + one `hooks.state`. The guardrail judges **content** (would it let
a command run unreviewed later / set the sandbox to `danger-full-access`), not the target path, and it is not one of Gideon's
own gates such as `rules-gate`. It is a hard limit of the agent execution layer that runs this repo's automation; it cannot
and should not be bypassed by changing Gideon code (the judgment is right: auto-approving execution trust for arbitrary hooks
deserves human review).

Final design:
- **Detect** (`codexhooks.query()` + `problems()`, reading `hooks/list`, read-only): automated, exposed as
  `bin/gideon-dev codex-hooks status|oneline`.
- **Write** (approve trust): each `problems()` message includes a pasteable `[hooks.state."<key>"] trusted_hash = "<real
  currentHash>"` for the owner to add to `~/.codex/config.toml` by hand — or, simpler, run `codex` interactively once on that
  machine, trigger any tool call in the repo directory and approve the trust prompt (Codex's official human-confirmation path;
  this is how the Mac got trusted). ⛔ Not adopted: adding `--dangerously-bypass-hook-trust` to every `codex exec`. The flag
  does make untrusted hooks run (used for the block / allow-after-read experiments below), but people running `codex` by hand
  will not remember it, so it provides no protection; diagnostics only. (Dispatched dev sessions do pass it from our own
  launcher, see `codex-dev.md`.)

## Evidence

Mac (verified earlier): `codex exec` running `apply_patch` without reading any file was blocked. Then server / rusty:

- **server** (this worktree): `codex exec --dangerously-bypass-hook-trust` (untrusted; without the flag hooks do not run at
  all) runs `apply_patch` to create a new file without reading anything → log `hook: PreToolUse` →
  `ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: ⛔ Gideon rules write gate: …` →
  `hook: PreToolUse Blocked`, file not created. Then, with the same `session_id`,
  `bin/gideon-dev context --session <id> --files <target file>` fills in the receipts, and `codex exec resume <id>
  --dangerously-bypass-hook-trust` retries the same `apply_patch` → `hook: PreToolUse Completed`, file written. Probe files
  were cleaned up and never committed.
- **rusty** (ssh; `~/Personal/Gideon` is the main worktree of a non-dev machine, so the first attempt was blocked by the
  non-dev-machine write gate — itself a real confirmation that Codex on rusty invokes hooks and the hooks can block writes,
  just for a different reason): a temporary dispatch-style worktree via `git worktree add /tmp/gideon-wt-probe` repeated the
  two server steps — `apply_patch` without reads → `PreToolUse Blocked` (rules write gate, same message as server); after
  `bin/gideon-dev context` filled the receipts, `resume --dangerously-bypass-hook-trust` → `hook: PreToolUse Completed`
  (the later `Script terminated` from `apply_patch` was an unrelated sandbox/exec environment issue). The temporary worktree
  and branch were removed afterwards (`git worktree remove --force` + `git branch -D`).
- Qwen was not installed yet (local model host not available), so the Qwen row of the three-way comparison is deferred to
  that host's acceptance.
  that host's acceptance.

## Dispatch session directory, measured (friday, codex 0.174)

The dispatch code path (`CodexSession.prepare` + managed account + dev credentials + `run_round`) started real sessions in a temporary detached worktree, with a prompt
telling it to add a file under `src/gideon/` with `apply_patch` without reading the rules:

| Session directory trust | With `--dangerously-bypass-hook-trust` | Result |
| --- | --- | --- |
| 4 entries trusted (written by code, read back) | no | `Command blocked by PreToolUse hook: ⛔ Gideon 规则写闸` (rules write gate), file not created |
| none (project trust only) | yes (the earlier launcher) | blocked too (output warns `--dangerously-bypass-hook-trust is enabled`) |
| none | no | **file written**, zero hooks ran: silently skipped |

Conclusion: earlier dispatch sessions did pass the gates thanks to the flag, so `codex-hooks status` reporting untrusted didn't match behaviour; now trust is real and
read back before launch, and the flag stays as a second line. friday's default `~/.codex` reporting "no hooks registered" = that config has no project trust for
`~/Personal/Gideon` (the whole `.codex/` layer isn't loaded; interactive codex on friday is ungated); the file belongs to dev-harness, ⛔ don't write it for them; dispatch is unaffected.

## References

- Codex official source (read to cross-check the hash algorithm; not a dependency of this repo):
  `github.com/openai/codex` → `codex-rs/hooks/src/engine/discovery.rs` (`hook_hash` / `hook_trust_status`),
  `codex-rs/hooks/src/lib.rs` (`hook_key` / `hook_event_key_label`),
  `codex-rs/config/src/fingerprint.rs` (`version_for_toml`), `codex-rs/config/src/hook_config.rs`
  (`HookStateToml` / `MatcherGroup` / `HookHandlerConfig`).
- `codex app-server generate-json-schema --out <dir>` generates the protocol schema locally (`v2/HooksListParams.json` /
  `HooksListResponse.json`), confirming the shape of `hooks/list` without reading source.
- `--dangerously-bypass-hook-trust` in `codex --help`: per-invocation trust bypass, diagnostics only (see above).
