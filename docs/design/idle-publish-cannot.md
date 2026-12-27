# Republish rules and the CANNOT fallback

> Home page `idle-publish.md`; graph `idle-publish-graph.md`; subgraph `langgraph-ladder.md`; code `src/gideon/idle/publishheal.py`.

## Republish rules

- Republish rules (code): only when the executor clearly says `failed` (not sent) is a new request_id (`idle-pb-<key>-<seq>`, key = item id + rev at approval, so re-approving after edits doesn't hit the old receipt) tried again; `unknown` / `sent` are never called again. The only other resend is the CANNOT fallback below (once). If the draft-review reply isn't `done` (unfinished / unmatched) → give only the original text, no "use the revision".

## CANNOT fallback

A publish call answering `CANNOT:` (read at once or by `peek`) doesn't go straight to manual. Code `idle/publishheal.py`, advanced in the `heal` node of the publish graph.

1. **Code gate** (failing = record unknown and ask Alex to check, no model): this publish popped an approval card; the reply is waiting for approval / has review wording, `STATUS`, a link; the words leave it unsure whether it went out
   (timeout, maybe, already, listed, mentions of ads / buyers); reply not fully read (`truncated`); a reason that is neither a photo problem nor an explicit "not sent" goes straight to pending repair (no model).
2. **Model gate**: the scene (CANNOT text, whole reply, number of images pushed to the phone, `photos_seen`, send receipt, previous publish instruction; address / phone / email masked first) goes to the escalation fallback subgraph
   (`agents/ladder`, local → cloud tier by tier). The model may only judge the reason: `photos_missing` / `temporary_glitch` / `none`.
   The subgraph only records the reason, ⛔ sends nothing itself, so the allowlist has no send / publish action names; sending stays in the publish graph's original node. Price / copy changes / tapping allow have no label.
3. **Retry once**: both reasons do the same: back to ready, resend the album images, read back N images, resend the same publish instruction (the judging step is in between, ⛔ don't assume the old images are still the latest).
   The instruction carries `second attempt` after the ref: `peek` finds its own sentence by the original text, an exact duplicate would match the old bubble and read the old `CANNOT`.
   Both with new request_ids, record `publish.healed` before acting: another CANNOT / image send unconfirmed → pending repair, ⛔ no more retries; unknown result → unknown.
4. Only a link read back (or entering review) counts as fixed. A card for a failed retry opens with the plain reason "Muse says it didn't receive the photos; one resend tried, still failing".

Better too many non-retries than too few: a duplicate listing is worse than Alex taking a look. Callers without a model (`Deps.agent` empty), an error judging the reason, or all tiers saying none → pending repair (`idle-publish-repair.md`).
