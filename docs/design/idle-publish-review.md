# Idle listing publishing: submitted to Facebook review (in_review)

> Split out of `idle-publish.md` (one-page limit); code `src/gideon/idle/publish.py` (`review_state` / `status_prompt` / `_in_review`);
> feature card `docs/features/idle-publish.md`.

## Why

Observed: after the owner allowed publishing, Muse replied with an empty `LINK:` / TITLE / PRICE 15 CAD / PHOTOS 1 / "Status: submitted for Marketplace review —
not yet visible to buyers until it passes". The old await_link only recognized links; peek kept reading this message and after 24 hours it fell to unknown, never reaching listed.
Muse doesn't speak up again on its own, so Gideon has to **ask** whether review passed.

## How it works

- **Recognize "in review"** (`review_state`, code): with a `STATUS:` field only its first word counts (LIVE / IN_REVIEW / REJECTED etc.); otherwise the whole sentence
  "submitted for … review / under / pending review". Future / negative ("will be / not yet submitted", "go under review") don't count;
  nor does Muse still awaiting approval ("will submit for review after approval"). A link plus "still in review" also counts as in review (buyers can't see it yet).
- **Saved replies count too**: if await_link's `last_reply` already said in review -> straight to in_review without peek (after the chat scrolls away, peek can't find the publish message, found=false).
- **Entering in_review**: send a "submitted to Facebook review, link will follow" card (Elsa DM; never an "awaiting your approval" card) and record `review_at`.
- **Periodic questions**: every `REVIEW_GAP` (also one gap right after submission) send `status_prompt` via `muse.chat` (check only; never resend / edit / contact buyers;
  asks for STATUS / LINK / TITLE / PRICE / PHOTOS / REASON), rq `idle-st-<key>-<n>`, id recorded before asking. The publish instruction is never resent.
- **Links need ITEM_ID**: the Meta AI app turns URLs in replies into "Log into Facebook" preview cards, leaving no URL in the text or UI tree (`LINK:` reads empty)
  -> both the publish instruction and the status query also ask for `ITEM_ID:` (the digits after `/marketplace/item/`; pure digits aren't turned into cards), and `check_listing` builds the link from it.
- **Reading the result**: STATUS live and a link in the `LINK:` field -> `check_listing` verifies title / price / photo count -> done (listed card with link,
  mismatches in yellow); STATUS rejected / without STATUS a whole-sentence "was / has been rejected" -> pending fix (not auto-dispatched), Elsa says "Facebook 审核没通过,Muse 说:…" (review failed, Muse says …).
- **Keep waiting**: ask failed / unknown / incomplete / unrecognized / Muse can't check (CANNOT) / unrecognized STATUS with a link -> ask again next round.
  Never moved to pending fix: if review passes later, republishing would duplicate the listing.
- Asked but no complete reply read (unfinished / can't tell which message / awaiting approval): record `status_text`; next
  round `peek` that message first (no gap wait, no new question); still nothing / not found after `MAX_TRIES` looks ->
  clear it and ask again after the gap.
- While another item is in sent / await_link (waiting for its own publish reply), no question this round: interjecting would stop its peek from reading a late reply.
- If Muse shows an approval sheet for a status question: Gideon never taps it (unknown intent) and tells the owner once with a card.
- `REVIEW_MAX` reached without a link -> unknown red card "check Your listings", never resent; handed over on time even if the phone stays busy (timeout checked before probing the phone).

## Existing options evaluated

- **Candidates**: (1) an official FB API for personal listing review status (none for individual sellers); (2) Gideon logging into FB to scrape Your listings (stored login,
  risk-control / ToS risk, already rejected in `idle-publish.md`); (3) letting Muse check (it's in the Meta AI app on the phone with Marketplace tools).
- **Maintenance**: (3) relies on Muse replying in KEY: format; anything unrecognized keeps waiting, with a 48-hour fallback to the owner; never silently misrecorded.
- **License**: in-repo code and the existing `muse.chat` only; no new dependencies.
- **Security**: no third-party network calls; the status question carries no floor / address (the title is omitted if it fails the privacy gate); read-only intent, approval sheets never tapped.
- Conclusion: build a sub-step on top of the existing `muse.chat`; nothing existing checks review status of listings published by Muse.

## Source of truth

The single source of truth for review status = NAS DB `gideon.idle_item` `draft.publish` (`stage=in_review`, `review_at`, `status_asks`,
`last_status_at`, `last_status_reply`); messages to Muse and replies = `gideon.muse_turn` (archived by the executor).

## Deriving facts that change

Question interval and cap live only in the constants `REVIEW_GAP` / `REVIEW_MAX`; status vocabulary only in `_STATUS_RE`.

## Agent fallback

No model in this step: Muse replies are parsed by code via KEY:; unrecognized -> keep waiting; at the cap -> the owner checks.

## What may change

- Muse changes how it phrases status replies: ask via `muse.chat` first, then update `_STATUS_RE` / `_IN_REVIEW_RE` and tests.
- Known follow-ups: re-reading the previous status question, truncated replies, STATUS LIVE with title and price both mismatched, `fields` truncating descriptions at STATUS.
