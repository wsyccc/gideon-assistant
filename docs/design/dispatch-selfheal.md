# Self-healing for stuck dispatch items

Motivation: dispatch used to get stuck silently, with the owner knowing neither that nor why. Modeled on dev-harness's fault-selfheal-gate / review-stall-gate / fault-selfheal-declaration (ideas only, nothing imported).

## Flow
After each session round in `Dispatcher._dispatch`: verified → clear the item's fault records (recovery goes to the daily summary); otherwise `park`, then `_heal`.
`selfheal.decide` (pure code, ⛔ never the model) classifies by verification text + failure kinds:

| Class | Criterion | Action |
| --- | --- | --- |
| REVIEW | text mentions unfixed review high/medium, or failure kind `review_blockers` | unpark, reopen, start another session ("keep fixing + re-review") |
| DEPLOY | `service_stale` / restart / generated files / migration | `_run_deploy` runs the steps and **reads back** (service version check, `gen --check`, `backlog db status`), then dispatches a finishing round; readback fails → push the owner. If a service is stale and autosync skipped it as busy, `restart_stale_when_idle` (= `deploy restart-idle`, up to 10 min per service, at most two rounds) runs and reads back; still busy (including pm2 held by dev-harness) → `retry_later` in 10 min, ⛔ no owner push; a real (non-busy) restart failure is reported first. Busy doesn't count as a deploy failure (`Ledger.busy_beat`); only `DEPLOY_BUSY_MAX` consecutive busy rounds are reported; a human ask in the same text is still reported, never swallowed. Pre-restart code freshness, version check and locks: `dispatch-selfheal-deploy.md` |
| TRANSIENT | rate limit / timeout / network / flakiness | back off 5/15/45 min (`heal/retry.json`, skipped by `next_item`); reported only after the same fault identity persists 3 ticks, once per period |
| TRANSIENT·Cloudflare | blocker carries `Cloudflare 临时拦截` (written by relay after backoff) or raw Cloudflare block-page text; judged before other classes ("Failed to authenticate" in the raw text doesn't go to HUMAN). Only Cloudflare markers / block-page boilerplate (captcha, enable cookies…) are stripped, ⛔ never whole sentences; remaining recognizable review / deploy / human blockers are classified normally. Per clause: boilerplate clauses only count recognized causes; other unrecognized text, hard errors or other transient faults → not the Cloudflare path; any other fault in between resets the count. Only real backoff / handoff skip the queue's failure count | fault identity fixed as `<item>:transient:cloudflare`, backoff 5 / 15 min; still blocked after 3 ticks → `handoff`: stay parked, add a backlog note "handed to the main session" (reopen after checking egress to redispatch), ⛔ no owner push, not in the daily summary |
| PROCESS | the dev workflow gates' own blockers (review round count / defer refused / done gate / not pushed / pre-push failed), with no hard error and no real ask (`real_asks`). Judged after DEPLOY / awaiting-live, before main-session | redispatch with the previous raw text + each gate's correct path, ⛔ no owner push; pushed only on the 3rd time for the same item, naming only the gate. Criteria, ordering and ops-item hints: `dispatch-selfheal-process.md` |
| SESSION / AWAIT_LIVE | blockers the main session can handle / only real-event acceptance left | hand to a repair session / no "stuck" card, one reminder of what to check next time; other human asks, unpushed / dirty tree / stale service / unfixed review, and unrecognized / unfinished clauses all disqualify it; see `dispatch-selfheal-route.md` |
| HUMAN | login / authorization / payment / public exposure / decisions, **and anything unrecognized** | push immediately: first line `<item>「<title>」卡住了,要你看`, the three-part plain-language format; "stuck at" is one plain sentence plus "who's handling it", no raw text; the raw verification text only goes to the `notify_human` event in `events.jsonl`; human asks inside parentheses / in the same clause as a known blocker are kept separately; clauses left with holes after masking are dropped, and "what you need to do" only picks real asks (see `dispatch-selfheal-process.md`) |

One text can hit several classes (e.g. a permission + a restart): the restart runs automatically; if `human_probe` finds the permission already granted nothing is reported, otherwise the remaining ask is reported after deploying.

## Gates
- Broken account / the same fault across several items: see "Broken accounts" below.
- Skip for this round: items dispatched in a queue round record their reopen count at completion; a later external reopen (main session resolved the blocker) allows another dispatch in the same round (`dispatch.skipped`); self-heal's own reopen happens before completion and doesn't cause reselection.
- Convergence gate: REVIEW records `(HEAD, unfixed count)` each round; 2 consecutive rounds with zero commits or no decrease → `stall`, push the owner with per-round snapshots; hard cap of 6 rounds.
- Persistence gate: fault identity = item + class + hash of the text without digits; ledger at `<dispatch state dir>/heal/ledger.json`.
- Declaration gate: `config/selfheal_declarations.toml` registers the self-heal category (persist / own / human / known + backlog ref) of every function in dispatch.py that calls `push_passive`; unregistered → `tests/test_selfheal.py` red.
- Self-heal successes / recoveries go to `heal/daily.jsonl`; `dispatch tick` pushes one summary per day (`send_daily_summary`); the end-of-queue summary no longer repeats items already pushed / healed (except a queue stop after 3 consecutive failures).

## Taking over q_runner.sh
`dispatch order <id…>` writes `order.txt` (human-set order ahead of priority; named items don't need auto; writes take `order.lock` + rename, exclusive with the coordinator's `queue.add`); `dispatch pause|resume` = drain switch; `dispatch heal` shows the ledger. `ops/q_runner.sh` is retired.

## Reopen and park markers

Criteria (reopen generation, shared_ok, delete after compare, etc.) moved to `dispatch-selfheal-park.md` (8 KB page limit).

## Broken accounts
Relay side (word lists, pool account switching, `Relay.fault`): "Broken accounts" in `relay.md`. If Claude exits on its first run without writing a session because of an account problem → `_first_run_fault`
(the pool's Claude word list `claude.classify_failure` first, e.g. session limit; Cloudflare doesn't count; rc=0 only via is_error / short output) still reports the account and keeps `fault`.
- `_account_fault`: a session result with `fault` → ⛔ no park / self-heal / owner push; redispatch the same item ("continue on another account", `pick_engine(avoid=the engine that just broke)`:
  switch vendors if possible, stay on codex if every Claude account is cooling), ⛔ without changing backlog status (open / doing can both restart); at most `ACCOUNT_RETRY_MAX` times per item,
  then back to open and DEFERRED to the breaker. Not applicable (normal park + self-heal): ops items (a write capability may have run; redispatch would repeat side effects), verification with unfixable failures
  (out-of-scope landing), backlog status changed by a human to something other than open / doing, failure to set back to open.
- `_breaker_check` (queue only): fault identity = account fault `account:<engine>:<pool id>:<class>` (paid keys separate from same-named subscriptions) / self-heal human ask
  `heal_sig` (only this item's id and its worktree path are masked; other digits / URLs kept; HUMAN / TRANSIENT only). Counts in `heal/breaker.json` (across ticks).
  `BREAKER_STREAK` (2) consecutive hits of the same identity → drain and stop dispatching (marker `BREAKER_NOTE`, not cleared by autosync) + one direct message: for account faults which account and
  what to do (`acctfault.plain_ask`), with the item back to open; for human asks, that these items are parked and to "resume dispatching" after `backlog reopen`. Any item finishing in between resets the count.
