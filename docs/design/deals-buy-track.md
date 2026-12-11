# Deals buy planning · scheduled tracking of the "cheapest path"

> Overview `deals-buy.md`; code `src/gideon/deals/buytrack.py` (subscription storage / push decision),
> `connectors/deals_buy.py` (three capabilities), `services/deals_kb/buy.py track-due` (scheduler); tests
> `tests/test_deals_buytrack.py`.

Requirement: if the owner isn't satisfied with a path, they can ask Elsa to watch X's cheapest path daily / weekly; it is
recomputed on schedule and the latest cheapest path is pushed. Saying "cancel the iPhone tracking" in any conversation, or
"cancel" in that push's thread, cancels it; existing subscriptions can be listed.

## Subscriptions (`buytrack.Store`, `~/.local/state/gideon/deals/buy-track.json`, lock `buy-track.lock`)

A subscription = id T<n> (monotonic, never reused), item + country + spec + budget + channel (same as `buy.Ask`), frequency
daily / weekly, end date (empty = until bought / cancelled), status active / cancelled / expired, next due time, last push
(final price + tactic signature + path name), request_id and time of creation / cancellation. Read-modify-write under the
lock with atomic replace.

## Three capabilities (called by Elsa, executor passes request_id)

- `deals.track` (write): create. An active one for the same item + country + spec -> only update frequency / end date and
  return the existing id (never a second copy); verify reads back active with matching fields. Missing country / missing
  spec for a spec'd product -> failed (before writing); the reply asks as `buy` does.
- `deals.untrack` (write): cancel by id (T3) or item word; an item word matching several active ones -> failed, listing ids
  to choose from (never cancel all); verify reads back cancelled.
- `deals.tracks` (read): list active + those cancelled / expired within 7 days.
- All three return a code-built `answer`; the exit gate checks Elsa's reply mentions the id and the result: claiming
  "cancelled / created" without the call -> rejected (the reason names which capability and id to use).

## Schedule (`deals-buy-track`, hourly on the server)

1. Non-blocking `buy-track-run.lock` (skip if the previous run is still going); past end date -> expired + one "no longer
   tracking" note; at most `[track] per_run` due subscriptions per run.
2. Due subscriptions run the same gather -> check -> price as the buy job (each with its own deadline); no result -> no
   push, retry in an hour; after `max_fail` consecutive failures move to the next cycle.
3. **Push or not** (`buytrack.should_push`): the first run always pushes (confirms tracking); afterwards only if the final
   price drops by >= max(`drop_abs`, last x `drop_pct`) or a tactic appears that wasn't there before (layer kind + source);
   otherwise only log "unchanged, not pushed".
4. Push (category deals, service `deals-buy-track`, evidence `deals-track:T3`, request_id = subscription id + attempt): body =
   the path DM + a last line naming the tracking id and how to cancel by replying "取消" (cancel). succeeded / unknown -> recorded as
   pushed (unknown is never re-pushed); failed -> retried next hour, at most 3 times per occurrence.

## Replying "cancel" in the thread

The push body carries "追踪〔T3〕" (tracking T3); the Feishu bot puts the notification text into the thread context (`elsa_ctx_block`).
The deals exit gate (`gate.context`) recognises a short cancel phrase (cancel / stop watching / bought it...) in a thread
containing "追踪〔T<n>〕", or a question naming "cancel the iPhone tracking / cancel T3" -> this turn must have called
`deals.untrack` (with that id) and the reply must mention the id and read-back result; otherwise rejected once; still not
done -> say honestly that it wasn't cancelled this turn and ask to reply "取消 T3" (cancel T3) again; never pretend it was cancelled.

## Source of truth / derived facts

- Subscriptions are this host's file (server only); every due run queries sources fresh, never reusing old material.
- Next due = last due + period (day boundaries in the household time zone, DST handled by tzdata); the end date ends at the
  end of that day in the household time zone.

## Agent fallback

- As for buy planning: the model only proposes, failed checks escalate, all failing uses the code baseline path; on a
  tracking run the baseline only counts as "unchanged" (never push "got more expensive" just because the downgrade lost layers).

## Change / failure handling

- Too noisy: raise `[track]` thresholds; too quiet: lower them. Many subscriptions cost model quota: `per_run` caps each run,
  due ones queue to the next hour.
- Corrupt state file: don't run, alert `deals.ops`; never rebuild as empty (would lose subscriptions). Unknown tool-call
  outcome: read back first, never create a second copy.
- Tool picking may miss the deals tools when a new thread's first message ("watch X daily for me") has no deals keyword ->
  the exit gate names the tool when rejecting; keyword additions are a separate dev task.

## Build vs. buy

- Candidates: (1) price alert services (camelcamelcamel / Keepa / RFD alerts); (2) cron + full push every time; (3) custom:
  subscription file + push only when cheaper / new tactic.
- Maintenance / licence: (1) watches a single merchant's list price, doesn't understand stacking, hosted service; (2) no
  dependency but spammy. Security: (1) shares purchase intent with a third party; (3) stays local.
- Decision: custom - subscriptions are a few dozen lines (`buytrack.py`), push decisions are code, reusing the buy job's
  gather / check / price.
