# Idle listing publishing: owner approves -> Muse reviews -> Muse publishes -> link read back

> Feature card `docs/features/idle-publish.md`; code `src/gideon/idle/publish.py`; the first half (registration / research / draft) is in `idle-listing.md`.

Listings use the public pickup line the owner saw; an old address requires a new preview; pickup lines in Muse edits are completed from config; `deal_pickup` is blocked before review and publishing; other copy exceptions check the final draft, request id and outbound text.

## Flow

Division of labor: Muse acts, Gideon guards. Gideon talks to Muse via `muse.chat` (executor receipt + archive in `gideon.muse_turn`); reading what Muse said later = `musechat.peek` (read-only).

| Sub-step (`draft.publish.stage`) | Status | What happens |
| --- | --- | --- |
| photos | reviewing | NAS images (max 10) -> phone `/sdcard/Pictures/Gideon-<id>/` (renamed 01.jpg…, media scan, `ls` read-back). No images -> manual |
| review | reviewing | `review_prompt`: full final text + "review only, do NOT publish, no tools" + fixed reply format `VERDICT: OK` / `VERDICT: CHANGES` + changed fields + `REASON`. Never includes the floor |
| await_alex | reviewing | Muse changes something / malformed / incomplete reply -> comparison card (original vs Muse), buttons "use Muse edit / use original / I'll publish myself"; edits failing ASCII / privacy gate get no "use edit" |
| ready | reviewing / publishing | Final draft settled (Muse OK = original, or the owner's choice); **photos first**: `muse.chat` with `album` / `photos=N` (`photos_prompt`, rq `idle-ph-<key>-<seq>`) sends images as chat attachments (Muse is in the cloud and can't see the album); one item at a time |
| photos_sent | same | Reached only with a succeeded receipt, `photos_seen == N` and Muse's receipt `RECEIVED: N`; publish is requested right after; unknown / wrong count or receipt -> manual, never resend; the id is recorded before calling, and a new id is used after an interruption |
| sent | publishing | **Persist first, then ask Muse to publish**: `publish_prompt` (once only, verbatim, "use the N images I just sent", reply `LINK / TITLE / PRICE / PHOTOS` or `CANNOT:`); failed -> back to ready and resend photos (so another item's images can't slip in) |
| await_link | publishing | Muse shows an approval sheet -> `muse.approve` verifies against the final draft and taps (mismatch -> deny and manual, `muse-approve.md`) / no link yet: `peek` from the next round, every round for the first 4, then at most hourly; 24 hours without a link -> unknown |
| in_review | publishing | Muse replies "submitted to Marketplace review": tell the owner once, ask read-only for status hourly to get the link; never manual / never resend; see `idle-publish-review.md` |
| done | listed | Link `facebook.com/marketplace/item/<id>` read back + title / price compared with the final draft; mismatches are still recorded as listed (the listing exists), with a yellow card listing them |
| manual | reviewing | Muse can't (`CANNOT`, no photos, copy non-ASCII / fails the privacy gate / > 1500 chars, review or publish failed 4 times in a row, unknown review result): card with reason + full text + album name, button "I've published" -> listed |
| unknown | publishing | Publish outcome unknown / no result recorded after asking (crash) / 24 hours elapsed: red card "check Your listings", button "already on Marketplace"; never resent |

- Price / description changes (any field) are never auto-adopted: only an owner tap puts them into the final draft; buttons carry this publish's `pk` (= item id + rev at approval), so stale / repeat taps write nothing.
- Retry rules (code): only an explicit executor `failed` (not sent) retries with a new request_id (`idle-pb-<key>-<seq>`, key = item id + rev at approval, so re-approval after edits doesn't hit old receipts); `unknown` / `sent` are never asked again. A review reply that isn't `done` (incomplete / unmatched) -> raw text only, no "use edit".
- Owner cards are written to `publish.notice` first and cleared only once sent (message_id received); unsent cards are resent next round under the same key, and **the flow does not advance until it's sent**, so the next card can't replace it.
- Phone unavailable (check-in window / held `device.lock`, `musechat.phone_busy`; `PhoneBusy` if hit mid-push, or an executor failed carrying `PhoneBusy.TAG`, recognized by `is_busy_msg`) -> phone steps (`PHONE_STAGES`) skip the round, **not counted**; await_link checks the 24-hour timeout before probing the phone. Real failures are tried once per round; manual after 4 rounds.
- Drafts Muse can't take (no price / non-ASCII / privacy gate) are judged before persisting reviewing and written as manual in one step; old records are re-judged next round. Cards show "(没有价格)" (no price) when missing.
- Concurrency: `idle-publish.lock` (non-blocking, shared by the scheduled job and `publish <id>`); every draft write carries the rev read (`transition(expect_rev=)`); a button and the job changing it simultaneously -> Conflict, skipped this round.
- The album is cleared (files + media index) before pushing; afterwards the directory must contain exactly this run's files; if `muse.chat` returns `unmatched` (our message not recognized), links in it aren't trusted and the next peek decides.
- Operations: `run.py publish [<id>] --real`, `run.py publish-preview <id>` (prints Muse text, no side effects). Dev-session `run` skips publishing.

## Existing options evaluated

- **Candidates** (photos: `muse-photo.md`): (1) official Marketplace API (none for individual sellers); (2) third-party useapi.net Muse MCP (unofficial, paid, hands over the account); (3) Gideon browser automation of FB (stored login, ToS risk); (4) Muse in the logged-in Meta AI app on the phone, via `muse.chat`.
- **Maintenance**: (4) relies on Muse's KEY: reply format and the app's resource-ids; anything unrecognized goes to the owner. **License**: adb (Apache 2.0), no new dependencies.
- **Security**: no third parties; FB login stays on the phone; no floor in prompts; approvals tapped only after verification (never "always allow"); publish sent once.
- Conclusion: build a publishing state machine on the existing `muse.chat`.

## Source of truth and periodic checks

- The single source of truth for status / sub-step / final draft / link = NAS DB `gideon.idle_item` (`draft.publish`); what was said to Muse = `gideon.muse_turn`.
- What Muse can do = its own description (archived); after app / Muse changes, ask again via `muse.chat`.
- Log: `~/.local/state/gideon/logs/idle-run.log`.

## Deriving facts that change

The link-wait cadence (every round for the first 4, then hourly, 24-hour cap) lives only in the constants `FAST_POLLS` / `POLL_GAP` / `WAIT_MAX`; renewal: `idle-keepalive.md`. Prices compare to the cent; titles ignore case.

## Agent fallback

No model in this stage: review / publish replies are parsed by code via KEY:. Muse (the agent on the other side) not following the format, incomplete, or unattributable -> to the owner (comparison card shows raw text only); Muse can't -> owner publishes manually.

## What may change / what to do on errors

- Links are verified only via Muse's title / price / photo count; FB pages are never scraped (login required).
- Errors: unknown publish outcome -> red card; the owner checks Your listings and taps "already on Marketplace"; never resent. Unsent cards -> resent next round under the same key.
- If Muse stops showing approvals or changes its reply format: ask via `muse.chat` first, then update `review_prompt` / `publish_prompt` / `fields`.

## Items from one-message selling

See `idle-chat-sell.md`: start first checks the content fingerprint at approval; photo push reads local photos on the server; a non-OK Muse review goes back to the chat for reconfirmation (no comparison card), reviewed only once. All publish instructions require `PHOTOS:` for count verification.
