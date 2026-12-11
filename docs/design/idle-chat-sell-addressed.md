# One-message selling: does a message that doesn't reply to the preview count as feedback?

> Split out of step 6 of `idle-chat-sell.md` (one-page limit); code `src/gideon/idle/sell.py` (`addressed` / `handle` / `classify` / `_edit`);
> feature card `docs/features/idle-chat-sell.md`.

## Why

While an item was being finalized, the owner asked an unrelated deals question in the Elsa DM (about a credit-card travel credit on a forum) without replying to the preview.
With the model unavailable, the degraded `handle` path ran; bare numbers and single-character verbs ("改 / 换 / 加", change / swap / add) in `EDIT_RE` classified it as a revision, replied "this comment wasn't applied", and the real question never reached the normal flow.

## Criteria (code)

Messages not replying to a preview go through `addressed` first: naming the id / a name fragment / "this one" / "代卖" (resale) / "广告" (ad), or "field name + edit verb" -> yes;
then topic words (deals / school / calendar, `OFFTOPIC_RE`) -> let through; field names or short messages up to `ADDRESSED_MAX` chars -> yes; long sentences and long questions go to the normal Elsa flow.
Batches: messages with topic words are taken out and not parsed, and the reply names them and asks to resend; supplements without topic words stay in the batch. Adding photos requires every message to address this item.
Cancellation needs an id / name / "this one" or a whole-sentence cancel phrase ("撤掉车位广告", take down the parking-spot ad, never withdraws this item). `EDIT_RE` numbers only count next to price / currency words, plus `parse_price` (incl. errors);
not replying to a preview, not naming this item and no extractable change -> let through, never replying "this comment wasn't applied".

## Known leftovers

Cancellation pointing to the nearest item; images + field revisions; recursive re-judging of item starts in batches; long sentences with prices in batches; "价格改成 1280.50 加币左右" (price about C$1280.50); "最低 100" (min 100).
