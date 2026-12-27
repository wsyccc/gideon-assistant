# Dispatch self-heal: reopen and park markers

> Split from `dispatch-selfheal.md` (8 KB page limit); see that page for the self-heal overview.

Reopen used to change only the status, so parked items kept being skipped by the queue (some went undispatched for a whole day). The criterion uses a **logical clock, ⛔ never wall-clock comparisons**: dispatcher `park(out, seen=…)` records the reopen count **as of when this round's session started** (a human reopen while the session runs can void this round's failure; ⛔ never read it after the session ends) (`_park_seen`: in DB mode only the main backlog source of truth `read_back`, no outbox overlay, no max with the local copy; in file mode the two copies may diverge, so take the max = the safe, stay-stuck side)
as `gen` (before self-heal "dispatches another round" it always rereads the real backlog as the next round's snapshot, so its own and external reopens during the run count as known (conservative); if unreadable,
the old snapshot gets +1 only when it really reopened itself (`_reopen` returned True, `seen_reopened_now`)); a reopen count in the backlog log > `gen` → the
marker is voided by the later reopen (`mark_void`). Old markers without `gen`: a reopen counts only if it is more than `LEGACY_SKEW_S` (10 s) later than the park; when unclear the marker still stands.
- **Voiding only affects "can this item itself be selected again"** (`self_parked`, item selection in `next_item`): a stale local copy that can't be deleted on another machine no longer blocks it; only a trustworthy
  backlog readback counts (`reopen_trusted`: in DB mode the DB must really be read and the local outbox must have no pending / failed operation for this item; `Dispatcher.backlog` creates a
  new instance each time, ⛔ so reading and judging must use the same one). **Dependency checks** (`dep_ready` / `_dep_problem`) are unchanged: any marker blocks (a park from a session that wrote
  done after a reopen and failed verification must not be treated as old; ⛔ gen / status are ignored).
- **Local leftovers that other machines can't delete**: when `park()`'s payload is really written to the shared table (`RETURNING` of `put`; rows blocked by a newer gen don't count), the local copy gets `shared_ok`; if the shared DB is readable but lacks the row = deliberately deleted (unpark /
  release / verification passed), so `parked_marks` ignores this local copy (blocks neither selection nor dependencies). A failed shared write (no `shared_ok`) / unreadable shared DB → still blocks.
- **Really deleting markers**: after CLI `backlog reopen` / coordinator `backlog.reopen`, `release_if_reopen_landed`: only when this reopen operation's uid really reached the DB and
  the source-of-truth readback (`read_back`) is still open does `release_reopened` run — the shared table is read, then "compare and delete" (`delete_if_at`, md5 of the whole outcome row must match; every park carries a unique `mark_id`, so a new park with the same content in the same second can't be deleted); locally it reads and deletes under
  `blocked/.lock`, deleting only voided markers; trace `reopen_unpark`. Can't delete / not landed / readback not open → the reopen still takes effect, with a stderr warning.
- Markers are read **before and after** reading the backlog and unioned (`union_marks`): reading only before misses a new park in between; reading only after lets a reopen in between clear markers and release an old done downstream.
- `park()`'s local + shared steps and the whole of `release_reopened` hold `blocked/.lock` (no interleaving on one machine; cross-machine interleaving at worst makes downstream wait longer — the safe side;
  done items go through `dispatch unpark`). Both copies never move `gen` backwards: a late write with an older gen doesn't overwrite a newer one, a newer write with the same gen does (same gen → same voiding verdict; ⛔ no wall-clock comparison); only old formats without gen on both sides compare times. Locally compared under the lock, in the shared table via `ON CONFLICT … WHERE`. dispatch self-heal's internal `_reopen` already unparks first.

## Alerts that need the owner: friday sends via server, batched resend, waiting-on-prerequisite is not pushed

`notify.owner_push` has `runs_on = server / mac / rusty`, so on friday (the dispatcher) it is `rejected` outright: every
"needs the owner" alert from the dispatcher (`notify_human_failed … rejected`) then stays undelivered, leaving only a line in
dispatch.log. Fix: when this machine is not in the capability's `runs_on`, `notifyclient.push` (`forward_alias`: the ssh alias
machine in runs_on, preferably server) runs `bin/gideon run notify.owner_push …` in server's clone over ssh (`push_via_server`;
idempotency / 24h dedup / readback all happen on server, ⛔ no separate sending channel). Text only (images / screenshots at
local paths do not get through); `GIDEON_DISPATCH_SESSION` is passed along (dry-run do-not-disturb still applies). Outcome:
ssh cannot connect / remote non-zero with no result = `failed` (may resend); timeout / rc 0 with no readable result =
`unknown` (may have been delivered, ⛔ no resend).

Undelivered alerts go to `heal/unsent.jsonl`; `flush_unsent` at the start of a tick resends them after tidying: only the latest
one per item is kept; dropped if the item is no longer `blocked / doing` (done / dropped / reopened) or its latest block reason
is waiting on another item / another repo (`selfheal.waiting_on`); if ≥2 remain they are sent as one digest (`unsent_digest`,
one line per item, at most 6 items), 1 is sent as is; marked reported only after a successful push, and on failure the tidied
ones are kept for the next tick; if the backlog cannot be read, send anyway.
`waiting_on` matches: "依赖 / 等 / 先" (depends on / wait for / first) before a backlog id, "之后 / done 后" (after / after done)
behind it, "前置没清完" (prerequisites not cleared), waiting on the account-pool repo / another repo; naming the owner in the
same clause, hard human matters and waiting for live measurement do not count.
`selfheal.decide` looks at it only where it would otherwise fall to "unrecognized → HUMAN", and takes `handoff` (`SH.WAIT`,
leaves a backlog note, ⛔ no push).
