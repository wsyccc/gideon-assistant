# Interactive main-session privileges

Design decision: the agent the owner is chatting with directly should have the broadest authority. Code directories stay **closed**
(still dispatched to the server); only **ssh changes** and **proxy commits** are opened. Criteria and ledger live in `src/gideon/dev/mainsession.py`, tests in `tests/test_mainsession.py`;
the gates involved are `docs/design/domain-gate.md` (domain coordination gate) and `docs/features/commit-gate.md` (commit gate).

Off-the-shelf options: Claude Code hook input + process environment are the only identity signals; nothing open-source fits, so it is custom (zero cost).

- **Identity**: `is_interactive_main` = hook input has no `agent_type`/`agent_id` + hook process env `CLAUDE_CODE_ENTRYPOINT=cli`
  + no `GIDEON_DISPATCH_SESSION`. dispatch / ask / relay sessions are `claude -p` (`sdk-cli`); the hook reads the claude process env, which Bash
  inside the session cannot change; anything unrecognized is treated as a sub-session. Codex / Qwen are never the main session.
- **ssh**: `domaingate.violation(..., allow_ssh=True)` skips the ssh-change check; `hooks.bash_violation` first logs each change segment (redacted) to
  `.rules-gate/main-ledger.jsonl`. Write capabilities via `bin/gideon run` are still gated per domain; expert sub-sessions are gated per domain as before.
- **Proxy commit**: before a main-session `git commit`, pre-bash drops a 2-minute token (`.rules-gate/maincommit/<session>`); commit-msg allows paths claimed by
  another session whose heartbeat (`.rules-gate/alive/<session>`, refreshed on every hook call) has been silent for 30 minutes, appends a proxy-commit trailer with the original session id,
  and logs `commit-proxy`. Owner session still alive -> still blocked. A non-main command touching these three file names -> blocked (prevents forged tokens).
- **Unchanged**: `--no-verify` / `commit -n` / force-push to main; code-directory edits belong to dispatch (`coord_gate` ignores this identity); the commit gate's test / doc
  / card-receipt requirements; secrets.
- Limits: commit-msg can only trust the `CLAUDE_CODE_SESSION_ID` env var; forging requires writing the token dir, which the rule above blocks;
  "owner session ended" approximates via heartbeat timeout, not a process liveness check.
