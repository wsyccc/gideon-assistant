# Self-healing for stuck dispatch items

Motivation: dispatch used to get stuck silently, with the owner knowing neither that nor why. Modeled on dev-harness's fault-selfheal-gate / review-stall-gate / fault-selfheal-declaration (ideas only, nothing imported).

## Flow
After each session round in `Dispatcher._dispatch`: verified → clear the item's fault records (recovery goes to the daily summary); otherwise `park`, then `_heal`.
`selfheal.decide` (pure code, ⛔ never the model) classifies by verification text + failure kinds:

| Class | Criterion | Action |
| --- | --- | --- |
| REVIEW | text mentions unfixed review high/medium, or failure kind `review_blockers` | unpark, reopen, start another session ("keep fixing + re-review") |
| DEPLOY | `service_stale` / restart / generated files / migration | `_run_deploy` runs the steps and **reads back** (service version, `gen --check`, `backlog db status`), then dispatches a finishing round; readback fails → push the owner. A stale service autosync skipped as busy gets `restart_stale_when_idle` (`deploy restart-idle`, ≤10 min per service, ≤2 rounds); still busy (incl. pm2 held by dev-harness) → `retry_later` in 10 min, ⛔ no push; a real restart failure is reported first. Busy isn't a deploy failure (`Ledger.busy_beat`); only `DEPLOY_BUSY_MAX` busy rounds in a row are reported; a human ask in the same text is still reported. Freshness, version check and locks: `dispatch-selfheal-deploy.md` |
| TRANSIENT | rate limit / timeout / network / flakiness | back off 5/15/45 min (`heal/retry.json`, skipped by `next_item`); reported only after the same fault identity persists 3 ticks, once per period |
| TRANSIENT·Cloudflare | blocker carries `Cloudflare 临时拦截` (from relay after backoff) or raw block-page text; judged first ("Failed to authenticate" there doesn't go to HUMAN). Only Cloudflare markers / page boilerplate are stripped, ⛔ never whole sentences; remaining review / deploy / human blockers classify normally. Unrecognized text, hard errors or other faults → not this path; another fault in between resets the count. Only real backoff / handoff skip the queue's failure count | identity `<item>:transient:cloudflare`, backoff 5 / 15 min; still blocked after 3 ticks → `handoff`: stay parked, note "handed to the main session", ⛔ no push, not in the daily summary |
| PROCESS | the dev workflow gates' own blockers (review round count / defer refused / done gate / not pushed / pre-push failed), with no hard error and no real ask (`real_asks`). Judged after DEPLOY / awaiting-live, before main-session | redispatch with the previous raw text + each gate's correct path, ⛔ no owner push; pushed only on the 3rd time for the same item, naming only the gate. Criteria, ordering and ops-item hints: `dispatch-selfheal-process.md` |
| SESSION / AWAIT_LIVE | blockers the main session can handle / only real-event acceptance left | hand to a repair session / no "stuck" card, one reminder of what to check next time; other human asks, unpushed / dirty tree / stale service / unfixed review, and unrecognized / unfinished clauses all disqualify it; see `dispatch-selfheal-route.md` |
| WAIT | waiting on another item / repo, Alex not named | `handoff` leaves a note, ⛔ no push; see `dispatch-selfheal-park.md` |
| HUMAN | login / authorization / payment / public exposure / decisions, **and anything unrecognized** | push at once: first line `<item>「<title>」卡住了,要你看` (stuck, needs you), three-part plain language with one sentence for "stuck at" plus who handles it; raw text only in the `notify_human` event in `events.jsonl`; human asks next to a known blocker are kept; only real asks go into "what you need to do" (`dispatch-selfheal-process.md`) |

One text can hit several classes (permission + restart): the restart runs; if `human_probe` finds the permission granted nothing is reported, else the remaining ask follows the deploy.

## Gates
- Broken account / the same fault across several items: see "Broken accounts" below.
- A Python rebase conflict in a worktree is judged by Git read-back, aborted automatically and redispatched, see [conflict recovery](hook-gate-errors.md).
- Skip for this round: queue-round items record their reopen count at completion; a later external reopen allows another dispatch in the same round (`dispatch.skipped`); self-heal's own reopen precedes completion, so no reselection.
- Convergence gate: REVIEW records `(HEAD, unfixed count)`; 2 rounds with no commits or no decrease → `stall`, push per-round snapshots; max 6 rounds.
- Persistence gate: fault identity = item + class + hash of the text without digits; ledger at `<dispatch state dir>/heal/ledger.json`.
- Declaration gate: `config/selfheal_declarations.toml` registers the category (persist / own / human / known + backlog ref) of every dispatch.py function calling `push_passive`; unregistered → `tests/test_selfheal.py` red.
- Successes / recoveries go to `heal/daily.jsonl`; `dispatch tick` pushes a daily summary (`send_daily_summary`); the end-of-queue summary doesn't repeat pushed / healed items (except a stop after 3 consecutive failures).

## Queue commands
`dispatch order <id…>` writes `order.txt` (ahead of priority, no auto needed; `order.lock` + rename); `dispatch pause|resume` = drain; `dispatch heal` shows the ledger. `ops/q_runner.sh` is retired.

## Reopen and park markers

Moved to `dispatch-selfheal-park.md` (8 KB page limit).

## Broken accounts
Relay side (word lists, pool account switching, `Relay.fault`): "Broken accounts" in `relay.md`. If Claude exits on its first run without writing a session because of an account problem → `_first_run_fault`
(the pool classifies the full text, `claude.classify_failure`, first, e.g. session limit; Cloudflare doesn't count; pool unreachable = unknown: no `fault`, record `account_fault_unknown`; rc=0 only via is_error / short output) still reports the account and keeps `fault`.
- `_account_fault`: a session result with `fault` → ⛔ no park / self-heal / owner push; redispatch the same item ("continue on another account", `pick_engine(avoid=the engine that just broke)`:
  switch vendors if possible, stay on codex if every Claude account is cooling), ⛔ without changing backlog status (open / doing can both restart); at most `ACCOUNT_RETRY_MAX` times per item,
  then back to open and DEFERRED to the breaker. Not applicable (normal park + self-heal): ops items (a write capability may have run; redispatch would repeat side effects), verification with unfixable failures
  (out-of-scope landing), backlog status changed by a human to something other than open / doing, failure to set back to open.
- `_breaker_check` (queue only): fault identity = account fault `account:<engine>:<pool id>:<class>` (paid keys separate from same-named subscriptions) / self-heal human ask
  `heal_sig` (only this item's id and its worktree path are masked; other digits / URLs kept; HUMAN / TRANSIENT only). Counts in `heal/breaker.json` (across ticks).
  `BREAKER_STREAK` (2) consecutive hits of the same identity → drain and stop dispatching (marker `BREAKER_NOTE`, not cleared by autosync) + one direct message: for account faults which account and
  what to do (`acctfault.plain_ask`), with the item back to open; for human asks, that these items are parked and to "resume dispatching" after `backlog reopen`. Any item finishing in between resets the count.
- Local codex binary broken (SIGILL): first run `_first_run_codex` self-heals back to a working version and keeps `fault` (kind=`broken`, no account);
  `_drive` verifies as usual first (unfixable failures such as an out-of-scope landing still block redispatch; a passed verification finishes normally); even if a session file was written it ⛔ never enters relay and goes straight to the engine-switch redispatch above; the breaker's direct message says "the local codex binary won't run, the account is fine" (`codex-binary-guard.md`).
