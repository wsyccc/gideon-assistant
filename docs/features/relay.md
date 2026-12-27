+++
id = "relay"
title = "Rate-limit relay"
summary = "relay watches one Claude / Codex / agy (cards codex-dev / agy-dev) session; on a rate limit it sleeps until the reset time from the session JSONL, then --resume continues it; quota reads session state read-only."
expert = "gideon-dev"
paths = ["src/gideon/dev/relay.py", "src/gideon/dev/quota.py", "src/gideon/dev/relaystate.py", "src/gideon/dev/rebaserecovery.py"]
design = ["docs/design/relay.md", "docs/design/dispatch-claude-ticket.md"]
tests = ["tests/test_relay.py", "tests/test_cloudflare_block.py", "tests/test_account_fault.py", "tests/test_pool_judge.py"]
+++
- Reset time and state detection (`quota.py`) are left to the account pool (`pool-judge-transcript.md`), no probing requests; can't tell = `UNKNOWN`, re-judge after one sleep.
- done / block markers end the watch; background start passes `--agent`. Block after three rounds without tool progress or with an unchanged rebase conflict.
- Inside dispatch sessions (env `GIDEON_DISPATCH_SESSION`) `relay start|run` is a no-op (`dispatch_owned`); `child_env` does not pass `GIDEON_DEV_SESSION`; `kick` = resume once right after taking the lock (repair round).
- End markers (done / blocked) can land after `step()` checks and before claude starts: `_resume_and_check` and `resume` re-check the marker and skip the resume if present.
- Child confirmed dead (first run / resume rc<0, including -9 on `run_timeout_sec`): `proc_gone`; even if the last record is a tool call (ACTIVE) the 2-minute "our own round ended" threshold applies instead of max(3×nudge, 1h). Hitting the limit calls `on_timeout`.
- A Cloudflare 403 block page is classified transient before auth: no account cooldown; resume after 5 / 15 min; still blocked → block (with `Q.CF_BLOCK_TAG` + the fixed sentence `Q.CF_BLOCK_WHY`) and hand to self-heal.
- Non-empty `Relay.model` / `Relay.effort` → resumes also pass `--model` / `--effort` (`model_args`; dispatch fills them from tier claude.dev); plain watches pass neither.
- Rate limited: only report to the pool to switch accounts, no local sleep (`_limited_via_pool`).
- A broken account is not a stuck item: the pool classifies the full FATAL text (`agents/acctfault.py` → `classify_text`, unreachable = unknown, no switch); an account-level fault is reported as AUTH / LIMITED and the account is switched; with no other account `Relay.fault` is kept, dispatch switches engine and redispatches ⛔ never parks, and the same fault on 2 items in a row trips the breaker, stops dispatching and sends one DM.
- Before each codex resume `trust_hooks` rewrites hook trust and reads it back; failure → block (like the agy pre-resume gate).
- Local codex killed by SIGILL: `binary_fault` self-heal + `fault.kind=broken` (no account attached), ⛔ no cooldown / account switch, dispatch switches engine (`codex-binary-guard.md`).
