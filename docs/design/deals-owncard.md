# Deals · asking about the welcome offer / progress of a card you already have

> Feature card `docs/features/deals-kb.md`; code `src/gideon/deals/owncard.py` (criteria), `connectors/deals.py::_owncard` (lookup),
> `gate.py::_render_owncard` / `problem` (answer and exit), `live.py::wanted / card_key` (live search), `services/deals_kb/answer.py::kb_text` (background composing).
> Test `tests/test_deals_owncard.py` (replays of real phrasings).

## Why

Asked "I opened this business card, what's its welcome-offer task now", Elsa answered with lists of hotel points-sale / discount promotions. Root causes: (1) there was no
"a card I already have" intent, so it listed deals; (2) the live-search criterion was fooled by the brand words in promotions, and an unverified personal card in the store counted as an answer;
(3) the list called entries without an end date (unverified) "valid".

## Criteria (code)

- **Intent** `owncard.asks`: 「我开了 / 我开的 / 批了 / 下卡…」 (I opened / got approved) + 「开卡任务 / 开卡奖励 / 进度 / 门槛 / 刷多少…」 (welcome task / bonus / progress / threshold / spend), or just 「开卡任务 / 开卡进度」; for generic words (progress / task / threshold) the question must mention a card (a passport application's progress ⛔ doesn't count).
- **Which card** `identity`: the question's concept groups (`live.groups`) minus intent words (welcome bonus, credit card…) and program-name fillers (Honors, Rewards…);
  business-card spellings (business / biz / 商务卡 / 商卡…) merge into one group; catalog aliases that aren't issuers (Aeroplan / Bonvoy) count as card names; a named issuer adds a group.
  Only card type / issuer left (just amex, "Amex Business card") = unrecognised → ask which card, no live search.
- **Card key** `key`: card name + issuer node (TD / CIBC Aeroplan ⛔ differ); `same_card` treats one side without an issuer as the same card (dedupe),
  the exit gate requires the lookup to name at least the issuer the question named (`covers`).
- **Is an entry this card** `matches`: the welcome-bonus node or text mentions a welcome bonus (just "card" doesn't count: a co-branded card room discount) + every card-name group is mentioned (body included) + business / personal agrees.
- **Live search?** `need_live`: search when no entry for this card has verified validity (active, started) and states a threshold / deadline (spend or swipe with number, amount or months; only an annual fee or "eligible purchases only" ⛔ don't count); entries without an end date still search.
  The record is reread before and after the background validity check (a job upgraded to an own-card question during the check ⛔ may not skip live search on unverified entries).
  A generic question about a card's welcome bonus (without saying I opened it) is judged the same in `live.wanted`.
- **One job per card**: the record carries `card` (card key); a generic rewrite in the same round and the original question with non-overlapping words and different qtype (list / method) still count as the same question (`live.decide`).

## Lookup, answer, exit gate

- `deals.search` with this intent in the original question → query the whole welcome-bonus category (⛔ matching by merchant name only finds the hotel node), `narrow` keeps only this card's entries
  (others are just counted `others_n`; drop the body once the card is matched), started entries with a threshold first, drill-down with the threshold / deadline wording; result `intent = owncard`, `card` (name, progress wording).
- Code answer (Q&A format, ⛔ no three-part / list): the verified entry (bonus text untruncated, end date, conditions / deadline) + "the end date is the public offer's application deadline,
  your spend period runs from card approval; the application page and approval mail prevail"; only unverified ones say not to rely on them yet; nothing stored says so; a running live search reports progress;
  the last line 「进度:」 (progress) says where to check (`owncard.PROGRESS`; Amex = the card's Welcome Offer progress in the app; unknown issuer uses generic wording).
- Exit gate: the question has this intent but wasn't queried with the original question → bounced to query the original words; still not → code queries with it (`params_for`), fallback = code answer;
  an unrecognised card passes the "which card" result of the original query; only this card's entries may be cited; the answer must say where to see progress (app / website / support…, "progress unknown" doesn't count); lines like "the X you opened… / not in the store… / progress:…" without amounts / dates / offer claims aren't checked word by word.
- Background composing (`answer.kb_text`): the prompt adds a "this question asks" part (threshold / annual fee / deadline, per application time, where to check progress, ⛔ no promotions).
- List `_render_offers`: 「现在有 N 个有效 offer」 (N valid offers now) counts active only; entries without an end date are 「另有 K 个没写截止日期、没核实」 (K more undated, unverified); the exit gate checks the count,
  the background knowledge-base context judges the same.

## Existing-solution review

- Candidates: (1) connect to the issuer account for real Welcome Offer progress (Plaid / bank APIs); (2) let the model recognise the intent from the prompt; (3) code criteria (this page).
- Maintenance: (1) no personal Welcome Offer progress API; (2) doesn't hold in practice. License: (3) in-repo code. Security: (1) bank authorisation leaves home; (3) no new outbound.
- Conclusion: build it — intent / card recognition / whether to search are all judgeable by code (`workflow.code-over-prose`), no new service; real account progress is for Alex to check in the app.

## Source of truth and periodic review

- Truth = the issuer's public offer page + the owner's own application page / approval mail (which prevail for a personal offer); store entries are curated copies, expired daily by the sweep.

## How changing facts are derived

- "Today" uses the family time zone; a public offer's end date ≠ the spend deadline (counted from approval, which Gideon doesn't know, so it only reminds).

## Agent fallback

- No new model calls; Elsa not querying the original question / listing promotions → bounced twice → code queries + code answer; background composing uses runner's fallback chain as before.

## Future changes

- New issuer progress wording: edit `owncard.PROGRESS` (verified ones only). Card matching too strict → one more live search (safe direction); too loose → tune `FILLER_WORDS` / `INTENT_WORDS`.
- One known leftover is tracked in the backlog.
