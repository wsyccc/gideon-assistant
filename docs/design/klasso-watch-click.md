# Klasso watcher: click conversations by preview, per-conversation dedupe check, stuck-ok_ts alert

> Part of feature card `klasso-watch` (main doc `klasso-watch.md`; jitter / click-did-not-navigate in `klasso-watch-jitter.md`); the gmail half is step 9 of `gmail-watch.md`.

## Problem

Clicks on conversations 5–8 in the list repeatedly left the URL on the previous conversation, so `ok_ts` stopped advancing. Gmail trusts only the whole-run `ok_ts`, so a message klasso-watch had already pushed was pushed a second time by the gmail fallback ("watcher missed it").

## Approach

- **Click by preview, wait for a hit before clicking**. Two root causes were measured:
  ① after opening a conversation the list reorders (item 8 moves to 7), so clicking by index hits a conversation already opened this run; ② right after `scrollIntoView`, the element under the point is still the list container while scrolling settles.
  Now the whole list is read once up front (`LIST_SIGS_JS`), and each item is located by exact match on its latest-message preview (last line of the signature, `list_preview`; hover hides the time and member order varies, only the preview is stable)
  (`item_selector`; for duplicate previews take the k-th; items are clicked even if the signature is known (except known "You:" ones) and the signature is not recorded this run, ⛔ so a reordered mis-click never marks the unopened one as read). `pg.click(…, wait_hit=CLICK_HIT_WAIT)` recomputes the centre every 0.15 s after scrolling and clicks only when the hit element is the target and the coordinates are stable for
  `HIT_STABLE_S` (0.6 s). Nothing within 4 s / not found -> `CDPError`, treated as not opened (signature not recorded, counts toward `conv_unopened`). `wait_hit` defaults to 0, so Klasso reply is unchanged.
- **Per-conversation complete round `conv_ok`**: when the API read the conversation and none of its new messages were deferred to the next run -> `conv_ok[conversation] = {t: run start, old: earliest message on that page,
  n: count (including recalled), sig}`; ⛔ refresh t even if the signature is unchanged (a new message in the same minute with the same preview keeps the signature). Gmail condition ① uses `max(ok_ts, t)`, but the page must cover 60 s before the email
  (`old` earlier, or fewer than half a page = the whole conversation; the first screen holds only 20 messages). So one unopenable conversation stalling the whole-run ok_ts no longer causes a re-push of what was pushed here.
  New messages pushed from a preview only (no full text) go into `unpushed` and are not evidence. A message in the API that is not recalled but has no id (or message is null) = not fully read:
  no conv_ok, signature not recorded, whole-run ok_ts does not advance (same as shell).
- **URL unchanged after a click**: before clicking, the conversation in the URL is noted (usually the one the panel auto-opened and this run did not click because its signature is known / "You:"),
  and after reading the list that item is identified (`same_conv`: the preview without its "sender: " prefix starts the last message from its API; only without the API is the right-pane text compared, ≥12 chars;
  ⛔ no whole-page substring, short / broadcast messages would match history; more than one match = unidentified).
  Clicked another item and the URL still shows that one → treated as not opened (signature not recorded, counted `conv_unopened`); ⛔ never record its content under the target's new signature.
  Clicked that very item / it can't be identified in the list (⛔ don't stall every item) → counted as opened. ⛔ "new requests after the click" is no proof of opening: the panel refreshes on its own.
- **New responses are judged by when the request was sent**: `cdp.Page` records `req_at[requestId] = wallTime` on `Network.requestWillBeSent` (unaffected by the event cap),
  `net_bodies` carry `sent`; before clicking, the page's `Date.now()` is read (same machine, same clock), and only conversation responses sent no earlier count as "arrived after opening".
  ⛔ Don't count copies by when the body was fetched: an old request sent before the click but arriving after it would end the wait early and confirm the new signature from a stale snapshot (missed push). Responses without a captured send time fall back to counting (among themselves). Redirects keep only the first send time.
- **Stuck-ok_ts alert**: no advance for more than `OK_STALE_S` (3 hours) -> system bot (`klasso.ops`) tells the owner once, with the last complete run time and where this run is stuck
  (cannot open / truncated / shell / API not read / not fully pushed). Keyed by stall start `ok_stale` (if there was never an ok_ts, from the first non-advancing run); it speaks again only after recovering and stalling again.
  "Sending" + title / body / request_id are persisted before pushing: if the process dies after pushing, the next run resends with the same id (the executor replays the receipt, no double push); an explicit failure uses a new id next time.
  Whole-run fetch failure / login loss have their own consecutive-failure alerts and do not use this one. For an empty page (first screen entirely dropped) `old` records this run's time; preview messages recorded by id before the upgrade are also added to `unpushed`.

## Gmail fallback note

- `fallback_note`: if `msg_seen` / `unpushed` has a `sent:` record for this conversation within ±60 s of the email -> "the watcher saw it too but it does not reconcile, possibly a duplicate"; only otherwise "the watcher missed it".
  For deferred fallbacks the note is fixed once and stored in the defer record (the re-sent body does not change); records created before the upgrade (no note key) keep the old note.

## Verification (server -> friday, read-only)

- Read-only `fetch_real` runs (no state writes, no pushes): before the change items 5–8 stayed on the previous URL, unopened 4; after, repeated runs read all 10 conversations by URL, unopened 0.
- Probe: `elementFromPoint` right after scrolling returns the list container; after opening item 6, item 8's preview appears at position 7 (list reorders).
