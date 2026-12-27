# Cannot publish → pending repair + repair ticket + resume when fixed

> The owner will not publish by hand, so there is no manual-publish card. Main page `idle-publish.md`; code
> `src/gideon/idle/publishrepair.py` (pure functions + ticket read/write), `publish.py` (`_repair` / `_file_repair` / `_settle`);
> tests `tests/test_idle_publish_repair.py`.

## Entering repair (`stage=repair`)

Only failures that **certainly did not publish** come here, recording the resume point `repair.from`:

| Case | Resume point |
| --- | --- |
| push images / review / send photos / ask to publish failed `MAX_TRIES` times in a row | the failed step |
| review result unknown; photo send unknown / wrong count or receipt / an old receipt after interruption says maybe sent | `review` / `ready` |
| Muse says it cannot publish and it cannot be fixed (`idle-publish-cannot.md`); approval sheet mismatch, denied | `ready`; if Muse did not clearly say it did not publish, ⛔ ticket not auto-dispatched, check Your listings first |
| draft Muse cannot take (no price / non-ASCII / privacy gate / too long), no usable image | the step where it happened |
| Facebook review rejected | `ready`, ⛔ ticket not auto-dispatched |

**Unsure whether it was published** (ask-to-publish result unknown; CANNOT wording unsure / an approval sheet appeared / reply
not fully read; link or review wait timed out) stays `unknown`: a red card asks Alex to check, button 「已在 Marketplace 上」
("already on Marketplace"), ⛔ no resume.

## The ticket and the one line

- Filed through the single ticket entry `coord.filing` (dedup), `kind=bug` P1, card `idle-publish`, expert gideon-dev; without a
  readback of the DB row the id is not recorded and it is retried next round.
- System faults are titled by failed step, so identical faults share one ticket; content / image / review rejection carry the
  item id, one each.
- The ticket holds only code-generated reasons. Muse / model text stays in `draft.publish.reason` (tickets are dispatched to
  sessions with write access, ⛔ never feed external text in as a task).
- From the `REPAIR_AUTO_MAX`-th repair of the same thing the new ticket is not auto-dispatched; neither when the reason mentions
  authorisation / spending. Such tickets carry the item id and ⛔ are never merged into another's. Item names stay out of
  tickets (generated from photos / models).
- After filing, Elsa sends a one-line card without buttons (one per repair entry; the key includes the count); if filing fails,
  nothing is sent yet.

## Resume

Each scheduled round reads the ticket status first (only the DB row; a done in cache / outbox does not count; no resume until
the one line has been sent): `done` → `stage=from`, counters reset, seq+1 (new request_id), final draft / album / review kept,
same approved copy (changes need new approval); the parked publish thread wakes next round. Other statuses (`dropped`,
unreadable) stay parked. Resumed publish instructions carry `resend N`, so `peek` does not take an old bubble. **A repair ticket
marked done therefore authorises resending as is**: ⛔ do not mark done what should not be resent.

## Old records and old cards

Pre-rollout `stage=manual`: never asked to publish (or asks all failed) → resume from the resume point; Alex had chosen
"publish myself", or asked and unsure → `unknown`, to check. Sent manual-publish cards are replaced by 「已作废」 ("void";
`MAX_TRIES` attempts); the old buttons `pub_listed` / `pub_manual` are ignored by code, so they can never mark published
(exception: an item with unknown result that never had a manual card still honours `pub_listed` on the old check card). The
comparison card's "I'll publish myself" button is gone.

## Existing options evaluated

(1) a sub-step in the existing publish state machine + the existing backlog (`coord.filing`); (2) the generic decision node
`decidegraph`; (3) an external task queue / ticket system. (1) adds only a pure-function module, still driven by the
`idle-publish` graph and 15-minute job; (2) waits for a button, not a ticket status; (3) needs a resident service. No new
dependency. Tickets go to the NAS backlog with reasons masked by the privacy gate (`publishheal.redact`), nothing to third
parties. Conclusion: in-house — nothing off the shelf resumes "this listing after the ticket is fixed".

## Truth, derivation, fallback

- Repair state, resume point, ticket id: NAS `gideon.idle_item.draft.publish`; ticket status: `gideon.backlog`, read live each
  round. Check `idle.list` for items long in `reviewing` and tickets that are `blocked` / `dropped`.
- Counts are code constants (`MAX_TRIES` / `REPAIR_AUTO_MAX`). No model here: category, resume point and permission are code;
  the model is used only earlier to judge a CANNOT cause.

## What may change / what to do on errors

Backlog DB unreachable → no ticket, no resume, next round. Resume fails again → repair again (new ticket). A dropped ticket
leaves the item parked; whoever drops it must tell Alex what to do (withdraw or edit). New failure exit: call `_repair` with a
resume point, ⛔ never send a manual-publish card.
