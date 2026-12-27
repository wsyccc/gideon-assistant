# Rate-limit relay (gideon-dev relay)

## Problem

Unattended dev sessions hit the Claude 5-hour or weekly quota and then sit on a rate-limit message until someone
types. relay watches one session; on a limit it **sleeps once until the reset time**, then continues with
`claude -p --resume <session> <resume prompt>` until the agent says it is done.

## Usage

```bash
# run inside a Claude Code session (picks up CLAUDE_CODE_SESSION_ID); stays in the background
bin/gideon-dev relay start --nudge-idle-min 20 [--prompt-file resume-prompt.md]
bin/gideon-dev relay status          # is the watch running, session state, recent events
bin/gideon-dev quota                 # read-only: is the session limited right now, and until when
bin/gideon-dev relay done --note 'finished X tonight'      # done: the watch exits
bin/gideon-dev relay block --reason 'owner must decide Y'  # stuck, needs a human: the watch exits
bin/gideon-dev relay stop            # stop manually
bin/gideon-dev relay clear           # clear done/block markers so the next start watches again
bin/gideon-dev relay start --agent gideon-dev   # session started with --agent: pass it on resume too, or the expert definition is lost
```

State lives in `~/.local/state/gideon/relay/<session>/`: `events.jsonl` (reason for every wait / resume / exit),
`relay.log`, `run-NNN.json` (`claude -p` output of each resume round).

## How "limited until when" is determined

When Claude Code hits a limit it appends a synthetic message to the session JSONL:

```json
{"type":"assistant","isApiErrorMessage":true,"error":"rate_limit","apiErrorStatus":429,
 "quotaLimits":{"status":"rejected","resetsAt":1788570600,"rateLimitType":"five_hour"},
 "message":{"content":[{"type":"text","text":"You've hit your session limit · resets 6:10pm (America/Vancouver)"}]}}
```

Prefer `quotaLimits.resetsAt` (exact, from the server); otherwise parse the banner (no timezone → **local time**,
not UTC); otherwise fall back to 30 minutes. **No requests are sent while waiting.** Logic in
not UTC); otherwise fall back to 30 minutes. **No requests are sent while waiting.** The logic lives in the account
pool (see `pool-judge-transcript.md`); only the **last** transcript record counts, and only if it is the synthetic limit

## Behaviour

| Last session record | relay does |
| --- | --- |
| limited, reset time in the future | sleep until reset + 90 s, then resume |
| limited, reset already passed (first time) | resume immediately |
| hit again after resuming, reset still not in the future | back off 5 / 15 / 45 / 135 min / 6 h; never hammer |
| 529 / network or other transient error | wait 2 / 5 / 15 / 30 min, then resume |
| Cloudflare 403 block page ("Attention Required! \| Cloudflare" / cf-ray; the CLI labels it authentication_failed) | transient (`quota.is_cloudflare`, a pool marker, checked before auth, same order as `agents.claude.classify_failure`): no cooldown, no switch; resume after 5 and 15 min; still blocked → block with `Q.CF_BLOCK_TAG` (fixed wording, never page text). Interrupted waits do not count; leaving the block resets the count. dispatch self-heal backs off / hands to the main session; the owner is not pushed |
| auth failure | write a block marker and exit (waiting will not help) |
| ended normally / stuck, with `--nudge-idle-min` | nudge after N idle minutes; if our own resume round ended without done → nudge again after 2 min |
| new records appear while waiting (someone resumed by hand) | yield and go back to watching |
| 3 resumes in a row with no change / round limit exceeded | write a block marker and exit |

## Lessons carried over

- Blind retries are very expensive (a weekly limit probed every 30 min = hundreds of hits), so use the
  structured reset time and sleep once.
- Interpreting the banner time as UTC wastes up to 15 hours.
- "Reset already passed" must not roll over to tomorrow (a 6-hour cliff); resume immediately + back off instead.
- Broad keyword matching misfires ~50% on real logs; only the banner phrasing and structured fields count.
- Children must drop `CLAUDECODE` / `CLAUDE_CODE_*` injected by the parent; a missing `USER` gives
  `Not logged in`; also drop `PYTHONPATH` (it points at the src of the checkout that started the watch, while a
  dispatch session lives in another worktree and would import the wrong code).
- Sleep in wall-clock chunks (≤60 s) so a laptop waking from suspend does not oversleep; on macOS wrap in
  `caffeinate -i` against idle sleep.

## Managed accounts (used by dispatch on the server)

`Relay(auth=SessionAuth)`: before each resume, get an account from a pool flow ticket (token via env). **On a limit relay no longer sleeps
locally until resetsAt**: `_limited_via_pool` only reports it to the pool. A new ticket = resume at once (`pool_swap`); only on "all full" does it
sleep until **the recovery time the pool gives** + 90 s; no account and no time = switch engine / block; pool unreachable = ask again in 5 minutes.
Each limit is reported once. codex / agy still use the old path.

`accounts_cooling.wait_reasons` records the reason per account. A ticket race gets one short wait and retry; any other `Wait(until=None)` records the
reason and stops waiting. Resumes keep the session's ticket, settled as ok only when the session wraps up successfully.

## Codex sessions

`Relay(codex=CodexSession, auth=CodexSessionAuth)`: the session file is the rollout under its CODEX_HOME; state comes
from `codexdev.session_state` (same SessionState); resume is `codex exec resume <thread>` with the prompt on stdin;
switching / cooldowns as above, `after_run` deletes auth.json; `before_run` renews dev credentials before each
round. Started only by dispatch; see `docs/design/codex-dev.md`. agy plugs in the same way, see `docs/design/agy-dev.md`.

## A broken account is not a stuck backlog item

Rationale: an org-level restriction (`codex_byok_restricted_by_api_credit_promo`) once read as a permanent error
parked a whole night's queue item by item instead of switching to the other Codex account.

- **Single judge = the account pool's `classify_text`** (`acctfault.py` via `poolclient.judge_text`, no local word list): rate limit → limited;
  auth / org restriction / no money → auth; overload is not the account's fault; pool unreachable = `unknown`: FATAL is retried as transient
  (parked only after 4 failed judgements), no switching, ⛔ no fallback to a local word list (`pool-client.md`). Oversized context etc. remain FATAL.
- **relay**: state is FATAL but the text carries these words → treat as AUTH / LIMITED (report `auth_failed` /
  `limited` to the account pool; switch and resume if another account exists). No other account → the blocked
  reason carries `ACCOUNT_TAG` and a structured `Relay.fault = {engine, account, kind, detail}` is kept; no usable
  account at all (`blocked: no account`, all tried on the first round) also keeps `fault` (kind=`no_account`).
  Paid-key slots are reported too. `fault.account_id` = account-pool id (`relay.account_id`; a paid key and a
  same-named subscription count separately). 3 switched resumes in a row without progress, stopped on an account fault → report the last
  account and keep `fault`; never record it as "no progress".
- **dispatch side** (switch engine and redispatch, never park, circuit breaker): see `dispatch-selfheal.md`.
- Locked by `tests/test_account_fault.py` (including the original error text and a replay of the failed night) and `tests/test_pool_judge.py`.
- A local codex killed by SIGILL is not an account problem: `binary_fault` (kind=`broken`, ⛔ no cooldown / switch; if the wrap-up marker was
  written before the crash, close out by it), see `codex-binary-guard.md`.

## Known limits

- Resumes are headless: the interactive terminal window does not show them; use `claude --resume <session>` to see
  the full record afterwards.
- Do not type into the original interactive window while a resume runs -- two processes would write one session.
- Sessions started by dispatch carry `GIDEON_DISPATCH_SESSION`: `relay start|run` inside them (targeting that
  session) is a no-op and dispatch watches them itself (otherwise the session takes the lock and dispatch gets
  `already running` and misjudges). `Relay.kick` is for dispatch repair rounds: resume once right after taking the
  lock, then keep watching; `extra_env` passes the variable to resume children, while a plain watch's `child_env`
  drops an inherited one.
- Without managed accounts (manual watches), waiting is the only option.

Dispatch stop-loss: see [rebase recovery](hook-gate-errors.md).
