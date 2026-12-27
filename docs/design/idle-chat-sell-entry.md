# One-sentence selling: entry guards and hand-off from the system bot

> Subpage of step 2 of `idle-chat-sell.md`. Code `sell.py` (`is_new_listing` / `mentions_selling`),
> `services/feishu_bot/sellhandover.py`, `bot.py` (`idle_fallback` / `sell_hidden_caps`).

## Why

Alex sent photos plus "help me sell … for C$40" in the "Gideon system" DM. All selling entries carried "not the system bot", so it fell to the chat model,
which picked the old `idle.register` (photos on the NAS), showed a confirmation card treating the asking price 40 as the original price, and never downloaded the photos.
The Elsa DM ends the same way when the model classifies such a sentence as "chat".

## Criteria (code, no model)

- **System bot DM** + Alex's image + mentions selling (`mentions_selling`) → graph node `sell_handover`: the system app fetches the image (the Elsa app can't read
  that chat) → opens the listing → preview sent through the Elsa DM → one reply in the original thread. Unsure (asks how much, price not in Canadian dollars), image download failure, DB unreachable → fixed reply asking to send it to Elsa.
  Reporting a selling bug ("the selling preview is wrong, fix it"), cancelling / negation, asking about the result ("is it listed") are not taken; image-bearing selling words in a reply get a fixed "please go to Elsa", ⛔ no second listing.
  After an error read the DB back: already registered → tell him not to resend; only if not registered ask him to send it to Elsa.
- **Elsa DM**: a selling sentence with image, not replying to anything else (`is_new_listing`, including 「想卖 40 刀」 "want to sell for $40"), where the model picked chat / follow-up → opens a listing instead.
  When replying to something else, 「我想卖 30」 ("I want to sell at 30") still takes the price change path. Photo first in the inbox and words later counts too; but with one being drafted, only an explicit "sell this" opens a new one.
- 「原价 100,想卖 40」 (originally 100, want 40) lists at 40 (same with the original price in another currency); 「原价 100,按原价卖」 (sell at the original price) lists at 100, 「不要按原价卖」 (don't sell at the original price) ignores the original price.
- 「卖家想卖 40,我打算买」 (the seller wants 40, I plan to buy) is someone else selling, not taken.
- In turns with images or talking of selling, the chat model's tool list / full capability list has no `idle.register`, and forced calls are refused (`hidden_caps`).

## Redelivery and catch-up

Deduped by message id (`chat.srcs`; those merged into an old listing as additions use `chat.edit_mids`), redelivery ⛔ never opens another. Missed system-bot messages are caught up on server (read-only by default):
`bin/gideon-python services/feishu_bot/sellhandover.py <message_id> [--real]` (`--real` returns 1 if nothing opened).

## Off-the-shelf evaluation

Candidates: only reply "send it to Elsa" (he must resend photos) / swap the image-fetching client in the existing `sell.handle`. Maintenance: only Feishu APIs already in use;
license: no new dependency; security: images still stored only locally on server, no new egress.
Conclusion: use as-is — the existing selling flow with one entry node; only unsure cases get the fixed sentence.

## Source of truth, derivation, agent fallback, what may change

- Truth: items only in `gideon.idle_item`; criteria only in code.
- Derivation: price and whether it is selling are extracted from each message's original words.
- Agent fallback: the entry calls no model; if copywriting fails, as in `idle-chat-sell.md`.
- May change: the system app loses image permission → reply 「没下载下来」 (couldn't download) and ask to send to Elsa.
