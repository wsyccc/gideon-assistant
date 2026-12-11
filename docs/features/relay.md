+++
id = "relay"
title = "Rate-limit relay"
summary = "relay watches one Claude / Codex (card codex-dev) session; on a rate limit it sleeps until the reset time from the session JSONL, then --resume continues it; quota reads session state read-only."
expert = "gideon-dev"
paths = ["src/gideon/dev/relay.py", "src/gideon/dev/quota.py"]
design = ["docs/design/relay.md"]
tests = ["tests/test_relay.py", "tests/test_cloudflare_block.py", "tests/test_account_fault.py"]
+++
- Reset time and state detection (`quota.py`) delegate to `model_accounts.pool.classify_transcript` / `sessionstate` / `ratelimit`; no probing requests.
- done / block markers end the watch; background start must pass `--agent` or resumes lose the expert definition.
- Inside dispatch sessions (env `GIDEON_DISPATCH_SESSION`) `relay start|run` is a no-op (`dispatch_owned`); `child_env` does not pass `GIDEON_DEV_SESSION`; `kick` = resume once right after taking the lock (repair round).
- End markers (done / blocked) can land after `step()` checks and before claude starts: `_resume_and_check` and `resume` re-check the marker and skip the resume if present.
- Child confirmed dead (first run / resume rc<0, including -9 on `run_timeout_sec`): `proc_gone`; even if the last record is a tool call (ACTIVE) the 2-minute "our own round ended" threshold applies instead of max(3×nudge, 1h). Hitting the limit calls `on_timeout`.
- A Cloudflare 403 block page is classified transient before auth: no account cooldown; resume after 5 / 15 min; still blocked → block (with `Q.CF_BLOCK_TAG` + the fixed parenthesised `Q.CF_BLOCK_WHY`, which self-heal removes exactly) and hand to self-heal.
- Non-empty `Relay.model` / `Relay.effort` → resumes also pass `--model` / `--effort` (`model_args`; dispatch fills them from tier claude.dev); plain watches pass neither.
- A broken account is not a stuck item: FATAL text with account-level words (vocabulary in `agents/acctfault.py`) is reported to the pool as AUTH / LIMITED and the account is switched; with no other account `Relay.fault` is kept, dispatch switches engine and redispatches (never parks), and the same fault on 2 items in a row trips the breaker, stops dispatching and sends one DM (`relay.md`, "broken account").
