# A relayed price change meets Muse's approval sheet

> Split from step 3 "relay the decision" of `idle-buyers.md` (page limit). Code `src/gideon/idle/buyers.py` (`_approval` / `_after_allow` /
> `price_expect` / `listed_price`) + `src/gideon/connectors/museapprove.py` (kind=price).

## Problem

Alex approves a keep-alive price-drop suggestion; when Gideon relays the change, Muse pops an Allow / Deny approval sheet and `muse.chat` returns `reply_status=approval`. The relay used to accept only `OK`, so it recorded `refused` and asked Alex to do it on the phone.
The card also showed two different original prices (the draft's `price_cad` as list price, the live Marketplace price in the summary).

## How

1. `keepalive_price` / `price_change` approved (with an amount) and the relay returns `approval` → `relay.state=approval`, then `muse.approve` **kind=price**:
   expected = item number + final title + ad link + the amount Alex approved, `mismatch=skip` (`price_expect`). Other kinds (meet-up / decline / mark sold)
   waiting for Allow stay refused + red card.
2. Persist `approving` before tapping (crash in between → unknown + card next round, ⛔ no re-tap); each call uses a new request_id (a failed receipt would replay); phone busy doesn't count,
   failed counts (`APPROVE_TRIES`), total calls `APPROVE_CALLS`.
3. allow / none (sheet already gone when tapping) → `allowed`, then each round `peek` the reply to the relay (read only): OK → done; `CANNOT` → refused + red card;
   a price-drop suggestion answered otherwise → done (keep-alive reads the live price); another sheet → check again (no back and forth within a round, at most `APPROVE_MAX` auto allows);
   unreadable throughout `AFTER_ALLOW_WAIT` → price drop done (keep-alive read-back; red card after 48h without), others unknown + red card.
4. Mismatch / unrecognized / tap failed / unclear → `relay.state=owner` (unclear: unknown) + card "please look at Muse's price approval" (what doesn't match, what the new price should be),
   ⛔ no auto allow, ⛔ no tapping Deny. Keep-alive records `owner`, and `unknown` in the approval stage (probably tapped), as `approved` and waits for a status read of the live price.
5. While a price approval is unsettled (approval / approving / allowed; handed to Alex / unknown within `AFTER_ALLOW_WAIT` from `relay.sheet_at`,
   `price_sheet_open`), other relays, chat reads and standing rules pause (a new sheet would cover it, and a chat peek would take it for its own "waiting for Allow").
   none when tapping, then a later peek sees the sheet → hand to Alex, ⛔ don't keep waking the phone. Unclear cards say "may already have been tapped".
6. The card's list price = `listed_price`: keep-alive live price > price-change read-back > listing read-back > final > draft, same source as the price-drop card's current price (`keepalive.current_price`).
7. After allow, a peek sees a sheet but can't find the relay message (the sheet covers the chat) → can't tell which one, ⛔ no tap, ⛔ no state change; send one
   "take a look" card (record `covered` only once sent, once per confirm).

kind=price check (`museapprove.judge`): the 「操作」 (action) field must exist and the action must be 「编辑」 (edit) only (⛔ not judged from the plain summary); title and 「新价格」 (new price) must be readable; fields limited to `PRICE_FIELDS` (action / listing or product /
link / current status / new price), extra description / category / 「价格」 (price) → skip; allow only if new price = amount and link / id match. With a link on the sheet, identify by link
(Marketplace item id), a different title is fine (a listed title can be rewritten while the DB final is the old one);
without a link compare titles; neither verifiable → skip (⛔ never approve another ad on amount alone).

## Source of truth / derivation / agent fallback / changes

- Truth: decision in `gideon.idle_ask` (status + relay); live price in `draft.keepalive.status.price`; sheet content = phone dump (edit-sheet fixture).
- Derivation: no hard-coded coordinates or prices, every screen read is checked; the amount is only `amount_cad` on the confirm.
- Agent fallback: no model, unrecognized goes to Alex with the reason.
- Changes: the app renames fields → kind=price skip and Alex gets a card; a dev session dumps once per "source of truth" in `muse-approve.md` and updates `FIELDS`.
- When the resale graph migration lands, "waiting for approval" becomes an interrupt node.
