# Idle listing publishing: owner approves -> Muse reviews -> Muse publishes -> link read back

> Feature card `docs/features/idle-publish.md`; code `src/gideon/idle/publish.py`; the first half is in `idle-listing.md`; the graph that drives it in `idle-publish-graph.md`.

Listings use the public pickup line the owner saw (an old address needs a new preview; lines in Muse edits are completed from config); `deal_pickup` is blocked before review and publishing; other copy exceptions check the final draft, request id and outbound text.

## Flow

Muse acts, Gideon guards: it talks via `muse.chat` (executor receipt + archive in `gideon.muse_turn`) and reads later replies with `musechat.peek` (read-only; avoids check-ins, takes the lock, turns the screen off).

| Sub-step (`draft.publish.stage`) | Status | What happens |
| --- | --- | --- |
| photos | reviewing | NAS images (those the draft picked, max 10) -> phone `/sdcard/Pictures/Gideon-<id>/` (renamed 01.jpg…, media scan, `ls` read-back). No images -> repair |
| review | reviewing | `review_prompt`: full final text + "review only, do NOT publish, no tools" + fixed reply format `VERDICT: OK` / `VERDICT: CHANGES` + changed fields + `REASON`. Never includes the floor |
| await_alex | reviewing | Muse changes something / malformed / incomplete reply -> comparison card (original vs Muse; a suggested price below the floor is marked "visible only to you"), buttons "use Muse edit / use original"; edits failing ASCII / privacy gate get no "use edit" |
| ready | reviewing / publishing | Final draft settled (Muse OK = original, or the owner's choice); **photos first**: `muse.chat` with `album` / `photos=N` (`photos_prompt`, rq `idle-ph-<key>-<seq>`) sends images as chat attachments (Muse is in the cloud and can't see the album); one item at a time |
| photos_sent | same | Reached only with a succeeded receipt, `photos_seen == N` and Muse's receipt `RECEIVED: N`; publish is requested right after; unknown / wrong count or receipt -> repair, no resend on the spot; the id is recorded before calling, and a new id is used after an interruption |
| sent | publishing | **Persist first, then ask Muse to publish**: `publish_prompt` (once only, verbatim, "use the N images I just sent", reply `LINK / TITLE / PRICE / PHOTOS` or `CANNOT:`); failed -> back to ready and resend photos (so another item's images can't slip in) |
| await_link | publishing | Muse shows an approval sheet -> `muse.approve` verifies against the final draft and taps (mismatch -> deny and repair, `muse-approve.md`) / no link yet: `peek` from the next round, every round for the first 4, then at most hourly; 24 hours without a link -> unknown |
| in_review | publishing | Muse replies "submitted to Marketplace review": tell the owner once, ask read-only for status hourly to get the link; never to repair / never resend; see `idle-publish-review.md` |
| done | listed | Link `facebook.com/marketplace/item/<id>` read back + title / price compared with the final draft; mismatches are still recorded as listed (the listing exists), with a yellow card listing them |
| heal | publishing | Publish replied `CANNOT:`: judge the cause and retry once |
| repair | reviewing / publishing | Certainly not published and the program cannot fix it: file a repair ticket, Elsa sends one status line, resume from the resume point once the ticket is done (`idle-publish-repair.md`); ⛔ never handed back for manual posting |
| unknown | publishing | Publish outcome unknown / no result recorded after asking (crash) / 24 hours elapsed: red card "check Your listings", button "already on Marketplace"; never resent |

- The approval sheet shows the Marketplace top-level category name (`Baby & Kids` appears as `family`): the expectation includes it (`SHEET_GROUP`, only values seen on the real device).
- Price / description changes (any field) are never auto-adopted: only an owner tap puts them into the final draft; buttons carry this publish's `pk` (= item id + rev at approval), so stale / repeat taps write nothing.
- Retry rules and the CANNOT fallback: `idle-publish-cannot.md`.
- Owner cards are written to `publish.notice` first and cleared only once sent (message_id received); unsent cards are resent next round under the same key, and **the flow does not advance until it's sent** (no photo push, review, publish or peek), so the next card can't replace it.
- Phone unavailable (check-in window / held `device.lock`, `musechat.phone_busy`; `PhoneBusy` if hit mid-push) -> phone steps (`PHONE_STAGES`) skip the round, **not counted**; if the phone is taken after the precheck (the executor turns it into an ordinary failed whose receipt message carries `PhoneBusy.TAG`, recognized by `is_busy_msg`) -> only the request_id changes, not counted; await_link checks the 24-hour timeout before probing the phone (so it reaches the owner on time even if the phone stays busy). Real failures are tried once per round; repair after 4 rounds.
- Drafts Muse can't take (no price / non-ASCII / privacy gate) are judged before persisting reviewing and written as repair in one step; old records are re-judged next round. Cards show "(没有价格)" (no price) when missing.
- Concurrency: `idle-publish.lock` (non-blocking, shared by the scheduled job and `publish <id>`); every draft write carries the rev read (`transition(expect_rev=)`); a button and the job changing it simultaneously -> Conflict, skipped this round.
- The album is cleared (files + media index) before pushing; afterwards the directory must contain exactly this run's files; if `muse.chat` returns `unmatched` (our message not recognized), links in it aren't trusted and the next peek decides; a late Muse approval is still verified before tapping.
- Operations: `run.py publish [<id>] --real`, `run.py publish-preview <id>` (prints Muse text only). Dev-session `run` skips publishing.

## Existing options evaluated

- Candidates (photos: `muse-photo.md`): (1) official Marketplace API (none for individuals); (2) useapi.net Muse MCP (unofficial,
  paid, hands over the account); (3) browser automation of FB (stored login, ToS risk); (4) Muse in the logged-in phone app.
- (4) relies on the KEY: reply format and app resource-ids; anything unrecognized goes to the owner. adb is Apache 2.0.
- Security: no third parties, no floor in prompts, approvals tapped only after verification (never "always allow"), sent once.
- Conclusion: (4), a publishing state machine on the existing `muse.chat`.

## Source of truth and periodic checks

- Single source of truth for status / sub-step / final draft / link = NAS DB `gideon.idle_item` (`draft.publish`); what was said to Muse = `gideon.muse_turn`.
- What Muse can do = its own description (archived); ask again after app / Muse changes.
- Log: `~/.local/state/gideon/logs/idle-run.log`.

## Deriving facts that change

Link-wait cadence: constants `FAST_POLLS` / `POLL_GAP` / `WAIT_MAX` only; renewal: `idle-keepalive.md`. Prices compare to the cent; titles ignore case.

## Agent fallback

Replies are parsed by code via KEY:; a model judges the cause only on CANNOT (`idle-publish-cannot.md`). Muse not following the format, incomplete or unattributable -> to the owner (raw text on the comparison card); unfixable -> repair.

## What may change / what to do on errors

- Links are verified only via Muse's title / price / photo count; FB pages are never scraped.
- Unknown publish outcome -> red card, never resent. Unsent cards are resent under the same key.
- Muse stops showing approvals or changes the reply format: ask via `muse.chat`, then update `review_prompt` / `publish_prompt` / `fields`.

## Items from one-message selling

See `idle-chat-sell.md`: start first checks the content fingerprint at approval; photo push reads local photos on the server; a non-OK Muse review goes back to the chat for reconfirmation (no comparison card), reviewed only once. All publish instructions require `PHOTOS:` for count verification.
