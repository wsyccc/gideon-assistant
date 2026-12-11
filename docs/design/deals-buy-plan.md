# Deals buy planning · material, stacking-plan checks and pricing

> Overview `deals-buy.md`; code `src/gideon/deals/buyplan.py`; background job `services/deals_kb/buy.py`; tests
> `tests/test_deals_buyplan.py`.

## Material (`buyplan.Material`)

Each item gets a number [n]: source id (source table / portal comparison / merchant price / registry), title, body
(truncated), link, date (post date / time read). Before any cloud call `scrub_for_cloud` runs, and chats only use redacted
`meta.chat`; total `MATERIAL_MAX` chars (fits a local model's context too). Structured items (merchant prices, portal rates)
also carry `price` / `rate` fields for the fallback path.

## The model only returns a plan (JSON)

`{"paths":[{title, merchant, pay, steps[], layers[], risks[]}], "unsure":[]}`, 1-3 paths. Layer `kind`:

| kind | meaning | numeric fields | applies to |
| --- | --- | --- | --- |
| base | list price (pre-tax) | amount | exactly one layer |
| promo | merchant discount | pct or amount, optional cap / min_spend | pre-tax |
| giftcard | gift card purchase discount | pct, optional cap | gift card face value (pay = giftcard) |
| loyalty | store points when buying gift cards (PC Optimum 5,000 pts / $50) | points + per or per_dollar, program, optional cap | gift card face value |
| portal | cashback portal | pct (cash) or per_dollar + program, optional cap | pre-tax |
| card_earn | card points | per_dollar + program | amount charged to the card (gift card cost / direct total) |
| card_offer | card offer (Amex Offers...) | amount or pct + cap, optional min_spend, `at` | owner must check |
| signup | sign-up bonus | amount or points + program, min_spend | requires a new card |
| other | trade-in / price protection etc. | amount | owner must confirm |

Each layer has `what` (<= 60 chars, plain Chinese), `ref` (cited material numbers), optional `needs` (something the owner
must do / check, e.g. search Best Buy under Offers in the Amex app).

## Code checks (`buyplan.check`; failure -> reasons fed back for a same-tier retry, then escalate)

- Required keys, correct types, count and length limits; every `steps` item cites [n] and every `ref` is a supplied
  number; no links.
- **Numbers are sourced**: every numeric field must appear in the cited material text (amounts with currency symbol / unit,
  percentages with %, same rule as `gate.money`).
- **Valid combinations**: exactly one base; giftcard / loyalty only with pay = giftcard; a card_offer with `at = merchant`
  only with pay = card (paying with a gift card doesn't trigger the card offer); points programs must exist in the valuation
  table (`deals_portals.toml [[points]]`).
- card_offer / signup / other and any layer with `needs` count as "needs your confirmation": excluded from the final price
  and listed separately as "extra savings".

## Code pricing (`buyplan.compute`; never use a model-written price)

1. B = base; certain merchant discounts -> B1; tax T = B1 x (1 + rate) (`[[tax]]`: Canada by `home_region`, US "tax extra",
   China tax-inclusive).
2. pay = giftcard: gift card face value = T; discount = min(T, cap) x pct; store points = floor(min(T, cap) / per) x points
   x valuation; card points on the gift-card purchase amount. pay = card: card points on T. Portal = B1 (pre-tax) x pct,
   capped.
3. Final price F = T - certain layers; savings = B x (1 + rate) - F. Each layer stores its formula ("$1,749.99 x 2% =
   $35.00") for the DM.
4. Order: lowest F first; the first is "cheapest now", the next two are alternatives.

## Fallback (all model tiers failed / out of time)

Code builds one baseline path from structured material: the lowest merchant price + that merchant's highest cash portal
(both cited); the conclusion states that no stacking plan was produced yet.

## DM and exit (`buyplan.render` / `problem`)

- Conclusion: "X (country, spec) cheapest now: <path>, final about $F (after-tax list $T0, save $S ~ p%)" + confirmable
  "extra savings $U". (Rendered in Chinese for the owner.)
- What happened: checked / not checked across source table + comparison + merchant prices + registry (each named, as
  `sources.unnamed`); valuation and tax assumptions.
- What you need to do: numbered steps each citing [n]; things to check yourself (which screen for card offers); read-only,
  no ordering.
- Details: per-layer formula + [n]; risks; 1-2 alternatives (final price + one line); source lines (title, link, source,
  date); how to set up / cancel tracking.
- `problem`: plain-language checks, every source named, every [n] has a link and date in its source line, and the final
  price in the conclusion equals `compute`'s result.

## Write-back to the KB

Web-search / merchant-price material (public pages) cited by the adopted path is written to `deals_raw` (source_id
`buy-web`, kind `web`, item_key = link hash, `meta.entry` = title + body); the extraction pipeline (`ingest.py`) extracts
offers, verifies sources and calls `KB.put` (link + fetch time). Mailbox / chat / group material already has its own ingest
path and is not duplicated. Write failures are only logged and never affect the DM.

## Build vs. buy

- Candidates: (1) let the model write the final price; (2) the "final price" of generic comparison / cashback extensions;
  (3) custom: the model only returns layers, code verifies sources and computes.
- Maintenance / licence: (2) is closed-source and doesn't understand gift-card and points stacking; (1) has no dependency
  but cannot be checked. Security: numbers from (1)(2) have no source.
- Decision: custom - pricing and checks are a few dozen lines of deterministic code (`compute` / `check`); see
  `deals-buy.md` for the overall evaluation.

## Source of truth / derived facts

- A number's truth is the cited material (merchant price API, portal page, registry's official page); each layer formula
  carries [n], and source lines carry link and date.
- Tax and points valuations are read from the registry; gift-card thresholds / caps from the material text; the final
  price is computed every time and model-written prices are never stored.

## Agent fallback

- Invalid model output: reasons fed back for a same-tier retry -> escalate -> all failing uses `fallback_plan` (structured
  merchant prices + generic cashback only).

## Change / failure handling

- New stacking method (e.g. a new points program): add the valuation in `[[points]]` first, then a layer in `KINDS` with
  its formula and tests; portal page changes are handled as in portal comparison.
