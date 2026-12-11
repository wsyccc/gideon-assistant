# muse.approve: Gideon verifies Muse's approval sheet and taps it itself

## Why

Before Muse calls a tool in the Meta AI app (publish a listing, renew, read Your listings) it shows an approval sheet "Allow / Deny · needs approval". Originally Gideon never tapped it
and always sent the owner a card to tap on the phone. Design decision: the owner's "发吧" (go ahead) on the Elsa preview already is the approval,
so Gideon taps it itself once the sheet's content matches the owner's final draft; the owner is involved only on mismatch / unrecognized sheets.

## How (`src/gideon/connectors/museapprove.py`, write capability `muse.approve`)

1. Phone gates as for `muse.chat`: owner only; check-in window / held `device.lock` -> `PhoneBusy` (failed, not counted); screen off with read-back when done.
2. Wake -> launch the app -> dump; judge only after **two consecutive identical reads of the sheet**. Any exception before tapping = not tapped (`BeforeEffectError`).
3. `find_card`: the screen must show Muse's "needs approval" (需要批准) marker, "Allow" must be in the Meta AI app, buttons and content must share a container without `hatch-*` chat nodes;
   otherwise not recognized (never assemble fields from the whole screen). The "Allow" text node is often not tappable (the parent is) -> use itself or the nearest tappable ancestor; "Allow" options in chat
   bubbles don't count; more than one tappable "Allow" -> unrecognizable, not tapped. Never tap "Always allow" (`ALLOW_RE` doesn't match it).
   Sheet content = text before the buttons; after a field label (title / price / description / photos …, Chinese and English) comes its value; the rest is "loose" text (headers).
4. `judge` (caller supplies `kind` + expectations):
   - `publish`: action is "create" (`ACTIONS`), title / price must be readable; title, price (only the whole string "[CA$]number[ CAD]"; other currencies / negatives /
     ranges = mismatch), description, category (a Marketplace category name that is a word subset of the draft's counts as equal, e.g. Home Goods -> home), condition (letters and digits only),
     photo count (only if shown) all equal -> **allow**; any difference -> **deny**, with per-field reasons. Description truncated (ellipsis) -> skip.
   - `renew`: action is "renew" (relist is a separate class, never renew), title must be readable and equal the registered item's; price / link must match if shown -> allow, else deny.
   - `read`: needs an "action" (操作) field whose whole sentence is in the read-only whitelist (`READ_ONLY_RE`: view [Marketplace] [listing] [status / expiry …]) -> allow.
   - Caller passes `mismatch=skip` (can't tell whether the sheet came from its own message) -> mismatches only skip, never deny.
   - Unrecognized action / not what the caller asked / a chained second action ("and" / "then", `COMPOUND_RE`) / another item id on the sheet /
     fields unreadable / "Allow" sharing one tappable control with "Deny / Always allow" -> **skip, never tap**.
5. After tapping: the sheet counts as gone only if two screens in a row have no "Allow / Deny" text outside bubbles and no "needs approval" marker (content change / scrolling / moving don't count); for allow, wait up to
   `CONTINUE_WAIT` seconds to see Muse continue (generating, or a last message that is new Muse text absent from the screen where the sheet vanished — old messages scrolling out / in don't count);
   `verify` decides. No read-back -> unknown, never re-tap.

**Real samples**: the create-listing sheet = header "创建 Marketplace 交易帖" + title / price / initial status / condition / category / location /
delivery / description; the edit-listing sheet = a plain-language Muse summary on top + a ScrollView with "action / listing or item / link / current status / new price"
(`tests/fixtures/muse_approval_edit_1207.xml`).
"Allow / Deny" are non-tappable TextViews; the tappable element is the wrapping View.
A read-only Your listings query (keepalive) showed no approval sheet; Muse answered directly.

The real create sheet had no photo count; photos are guarded before publishing by "photo send read back N + Muse receipt RECEIVED N" (`idle-publish.md`),
and `PHOTOS` is compared after listing.

## Callers

- Publishing (`idle/publish.py::_approval`): Muse returns `approval` (in the reply to the publish message, or seen later by peek; a sheet covering the chat with our message not found
  also counts) -> persist `publish.approve.state=sent` first, then tap, with a new request_id each time (a failed receipt with the same id would be replayed). If the sheet is gone when tapping (none,
  maybe the owner tapped) / already allowed -> later sheets aren't auto-tapped; a red card says "possible duplicate listing, check Your listings and deny if it exists". peek sees a sheet but
  can't find our message -> `mismatch=skip`. allow -> wait for the link; deny -> hand to the owner for manual publishing, card states the mismatch; skip -> card
  "the publish approval needs a look" (once); failed (phone busy not counted; not enabled / bad params counted) -> tap again next round, card after `APPROVE_TRIES`;
  unknown / crash at sent -> card, never tap again. **Each publish auto-allows only once**; a second "create" sheet (possible duplicate listing) -> card asks the owner.
- Keepalive (`idle/keepalive.py`): the status-check message -> `kind=read`, at most `STATUS_APPROVE_MAX` times, card if it can't tap; the renew message -> `kind=renew`
  (expect = final title + latest read price + listing link); deny -> renewal recorded failed + red card; card if it can't tap; renewals not finished that round are rechecked each round within `STATUS_WAIT`
  (at most `STATUS_APPROVE_MAX` times).
- Other Muse actions needing approval (price changes, deletions, buyer-related) that the owner hasn't confirmed on a preview still go to the owner (callers don't use `muse.approve`).

## Existing options evaluated

- Candidates: (1) set Muse's connector permission to "Always allow" (available in Muse settings): easy, but opens every tool call, including write actions Gideon didn't request —
  rejected; (2) a third-party Muse MCP (useapi.net, unofficial, needs the account); (3) a verify-then-tap capability on the existing `muse.chat` adb driver.
- Maintenance: depends on the sheet's field labels and "Allow / Deny" text; anything unrecognized skips to the owner, never a silent wrong tap. License: no new dependencies.
- Security: taps only what Gideon asked for, field-by-field verification, never "Always allow", read-back after tapping, unknown never re-tapped.
- Conclusion: build (3) — nothing existing drives Meta AI app approval sheets.

## Source of truth and periodic checks

UI source of truth = uiautomator dumps on the phone (Chinese app UI: `tests/fixtures/muse_approval_edit_1207.xml` + a create-sheet screen read).
After app updates, have Muse "change an item's price back to the original" to trigger an edit sheet and dump it read-only to check labels and button positions (never tap allow). Tap records = executor receipts.

## Deriving facts that change

Button coordinates are never hard-coded: each time the center of the nearest tappable ancestor of the "Allow / Deny" text node is used; field labels live only in the `FIELDS` / `ACTIONS` constants; unrecognized -> skip.

## Agent fallback

No model: recognizing the sheet, comparing fields, tapping and read-back are all code. Unrecognized / mismatched sheets go to the owner (card with the reason); a model never guesses whether to tap.

## What may change / what to do on errors

- The app renames field labels / header wording -> action unrecognized or title/price unreadable -> skip; the owner gets a "needs a look" card.
- Muse changes the title / price (even just case) -> deny, switch to manual, card names the field; the owner handles it on the manual-publish card.
- Tapped but no read-back -> unknown, never re-tap; check in the app whether the sheet is still there.
