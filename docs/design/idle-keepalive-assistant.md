# Platform reminder → keepalive: Facebook "Marketplace Assistant" asks "Have you sold this item?"

> Split out of `idle-keepalive.md` (page size cap). Code `src/gideon/idle/keepalive_assistant.py` (recognition / registration / prompt),
> `keepalive.py` (`_assistant_step` / `_assistant_readback`), `buyers.py` (`_platform_rows`); tests `tests/test_idle_assistant.py`.

## Why

**Facebook's own bot** (Marketplace Assistant) asks in Messenger about older listings: "It looks like you listed this item over 2 weeks
ago. Have you sold this item?". Conversation reading took it for a buyer and Muse marked `ACTION: OWNER confirm sold or not`, so Alex got a decision card for something the system can know itself.

## Why keepalive stayed not_due

- Every status check returned `STATUS: ACTIVE / EXPIRES: UNKNOWN / RENEW: NO`: **Your listings shows neither an expiry nor a Renew button** for the ad,
  which the code treats as normal (`idle-keepalive-noexp.md`), so `renew_due` is false every round.
- The code never assumes "30 days": expiry is only what Muse reads as `EXPIRES` ("facts that change" in `idle-keepalive.md`).
- Marketplace's actual renewal reminder is **this question the platform sends in Messenger** (2 weeks); individual sellers have no official API and the 7 / 14-day rules have **no official documentation** (⛔ don't infer by days).
  So keepalive must pick up this path: read the platform reminder → answer "not sold" from the record.

## Flow

1. **Recognize** (`buyers._on_inbox` → `_platform_rows`, code): sender contains `Marketplace Assistant`, or the whole sentence is a fixed form (`listed this item … ago` + `have you sold`)
   = platform message: `action` always cleared (⛔ never a buyer, ⛔ no decision card); the read prompt also tells Muse to mark it `BUYER: Facebook Marketplace Assistant`, `ACTION: NONE`.
2. **Fixed sentence "It looks like you listed this item over N … ago. Have you sold this item?" and the item for sale is identifiable** (display names can be spoofed, ⛔ no write on the name alone; other forms only go to the digest's "other") (first exact title sentence match (including word order), else the single most similar by word-set overlap ≥`MATCH_MIN` (0.8; an off-list ad with one extra word scores 0.75 and is not bound); ties / nothing similar ⛔ no guessing, not even with only one item listed — the platform may be asking about an ad Gideon doesn't manage; the read prompt asks Muse for the bot's full name)
   → `keepalive_assistant.note` registers `draft.keepalive.assistant.pending` (state=todo; same item and sentence once per 7 days, `seen` records the time; if this item has an unhandled question this one stays in the digest) + `keepalive.check_now` (triggers one check:
   ignores the 20-hour gap, still asks Muse only 9–21 local, waits at most `VERIFY_GAP` 1 hour). Not in the buyer digest.
   Unidentified item / other platform messages (removal / violation…) / registration failed → stays in the digest "other" (no decision, Alex can see it), ⛔ no auto answer; the bot's fixed reply after answering (`is_auto_reply`, whole-sentence match) is dropped.
3. **Answer from the record** (`keepalive._assistant_step`, same keepalive round, after the status check): needs a fresh status read **after** registration;
   - status ACTIVE (listed in DB) and `ASSISTANT: PENDING` → **persist `sent` first, then call** Muse (rid carries the registration time, so the same text 7 days later doesn't reuse an old rid; `answer_prompt`: reply "not sold / Still selling", choose Renew / Keep listed if offered; ⛔ never mark sold / delete / edit / relist / contact buyers);
     `failed` retries with a new request_id up to `ASSISTANT_TRIES` (3), then a red card; `unknown` / crash at sent → red card, ⛔ no resend; Muse says `CANNOT` → red card asking Alex to choose; awaiting approval → card asking Alex to look (⛔ don't tap for him);
     anything else → `claimed`.
   - ACTIVE but ASSISTANT unread / unrecognized: ⛔ no blind answer, wait for the next read, after 24 hours an explanation card; `NONE` = the platform question is cleared, ⛔ don't answer again.
   - Muse reads not-for-sale (SOLD / EXPIRED / REMOVED / UNKNOWN) = the record can't say, or no fresh status for 24 hours → one explanation card for Alex, ⛔ no auto answer
     (sales go through Muse's `record_sale` request, see `idle-buyers.md`). Items sold in the DB are not on the live list, the buyer stage doesn't read them, so the platform can't ask here.
4. **Read-back**: `status_prompt` asks one more field `ASSISTANT: PENDING | NONE` (does the platform bot still have an unanswered question on this ad); `done` only when the **separate** question after `claimed` reads ACTIVE + `NONE`
   (record `assistant.verified_at`; `noexp_since` treats it as "renewed once by the platform" and restarts the 14-day card); nothing within `VERIFY_MAX` (48 hours) → red card "platform question not read back", ⛔ no second answer.
   Old replies lacking the field / not exactly PENDING|NONE are not recorded, so they can't count as read back; the status prompt tells Muse to look at both Your listings and Messenger. `NONE` before answering after registration = cleared, ⛔ don't answer. After answering (including unknown / failed) ⛔ no renewal until a new read, so a cached RENEW: YES from before isn't used again.
5. **Approval expired / answer not sent → ask again** (an untapped approval just vanishes and the flow stalls at claimed): if a separate question 1 hour after `claimed` still reads ACTIVE +
   `PENDING` (readback proves it was not done, not an unknown result) → ask again with a new rid, `ASSISTANT_TRIES` in total with `failed` retries, then a red card; each approval reminder card key carries the attempt.
6. **⛔ Send Muse nothing while an approval is on screen** (a status question stuck unsent in the input box makes every later muse.chat refuse with "unsent draft",
   and buyer messages cannot be read): `claimed` and unfinished / replied approval, within 48 hours → before any sentence (status / read conversation / standing rules / relay / platform answer / renewal) first `card_open` (read-only peek),
   if present → `approval_held` / `inbox_held`. The status question ends with `Check <MM-DD HH:MM>` (peek matches by the original text, ⛔ not the previous round's reply); the current price only counts when the field is entirely a price.
7. **Keepalive as before**: when a check reads Renew / expiry near, `_renew_step` still renews per step 4 of `idle-keepalive.md` (persist before calling, read back).

## Off-the-shelf evaluation

- Candidates: (1) FB official API (none for individual sellers' Messenger / renewal); (2) third-party renew extensions (hand over the FB login); (3) Muse + the existing keepalive / buyer state machines plus a "platform question" branch.
- Maintenance / license: (3) no new dependency; security: login stays on the phone. Conclusion: build it — a branch on existing state machines; nothing off the shelf drives Muse to answer platform questions in Messenger and read back.

## Source of truth and periodic checks

- Truth = `gideon.idle_item.draft.keepalive.assistant` (`pending.state` todo / sent / claimed / done / owner / failed / unknown, `seen`, `verified_at`), `keepalive.check_now`;
  what was said to Muse = `gideon.muse_turn` (rid `idle-asst-*`). `keepalive:` lines in `idle-run.log` (`assistant:<id>`).
- Check: `pending.state` owner / failed / unknown (Alex got a card); `claimed` older than 2 days.

## Deriving changing facts

How often the platform asks and its wording change: ⛔ don't predict "asks after N days"; only fixed forms / senders read from conversations count. Wording changes (unrecognized) → back to the "other" digest (no decision), then edit `keepalive_assistant._SOLD_Q`.

## Agent fallback

Recognition / dedup / for-sale judgement / readback are all code; Muse not following `ANSWERED` / `CANNOT` / `ASSISTANT` formats → not read back, timeout red card to Alex, ⛔ no guessing.

## What may change / failure handling

- More buttons or wording (e.g. a direct Renew): `answer_prompt` already has Muse choose "not sold / Renew / Keep listed"; unknown forms go to "other", check `muse_turn` and add criteria.
- A real buyer mistaken for the platform: `is_platform` only takes senders containing `Marketplace Assistant` or a whole fixed sentence; a real buyer quoting both in one message still counts as buyer (test-locked).
- Red card "platform question not read back": open the conversation in Messenger and choose "not sold" if unanswered; if it recurs, check whether Muse can read that conversation.
