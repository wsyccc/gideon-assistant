# Deals · "I want to buy X" -> cheapest path you can act on now

> Feature card `docs/features/deals-buy.md`; pricing and checks `deals-buy-plan.md`; scheduled tracking `deals-buy-track.md`.
> Code `src/gideon/deals/buy.py` (recognise question / conditions / start job / Elsa's reply), `buyplan.py` (material / checks /
> pricing / DM), `buytrack.py` (subscriptions), `services/deals_kb/buy.py` (background job + tracking),
> `connectors/deals_buy.py`; registry `config/deals_buy.toml`.

Requirement: when the owner tells Elsa "I'm buying an iPhone 17 Pro Max soon", the deals expert should use every capability
to find stackable, actionable discounts (card-linked offers, gift cards such as One4all / Ultimate / AnyCard / Zift, US /
Canadian / Chinese card tactics), ask what it needs, and return the cheapest path actionable now. Optionally, Elsa sets up a
scheduled push of the latest cheapest path, cancellable at any time (including by replying "cancel" in the thread).
Read-only: never place orders, activate offers or buy gift cards on the owner's behalf.

## Flow

1. **Recognise** (`buy.wanted`): "buying X soon / want X / about to get X", "cheapest way to buy X". In `deals.search` it runs
   after slang and portal comparison ("which portal pays most at walmart.ca" is still comparison), before the method / offer KBs.
2. **Clarify conditions** (`buy.parse` / `missing`): country (always asked), spec (only if `[[product]]` registers one, e.g.
   iPhone storage), budget, channel. All asked at once; follow-ups in the thread ("Canada 256G") are matched by `buy.followup`
   from Gideon's question sentence, which carries the item, and merged. Budget / channel still unanswered after one round =
   unrestricted (stated); never guess country / spec. The exit gate's `params_for` gets the full canonical query (`buy.canonical`).
3. **Start the background job** (`buy.start`): only for questions the owner asks directly (as for live search). Same item +
   country + spec delivered within 6 hours -> return the previous conclusion; "re-check" forces a new run; already running ->
   say so. Reuses live search's `live.Store` / `claim` / `begin_push` (records under `deals/buy/`, must push within 30 minutes of claiming; pushed but not recorded
   -> answers "unconfirmed" for 60 minutes from the claim, ⛔ no restart).
4. **Gather** (`services/deals_kb/buy.py gather`; one failing source is just recorded as not checked): deals KB (product
   node + shopping + domestic sign-up bonuses), method KB (gift cards / MS), portal comparison (each candidate merchant),
   merchant prices (Best Buy Canada JSON API), deals mailbox (stored mail), forum tags, stored group posts, chat groups / RFD
   (NAS `deals_raw`; chats only via redacted `meta.chat`), web search, gift-card and card-offer registry (cited, with dates).
5. **Model proposes, code checks and prices** (`deals-buy-plan.md`): every number must appear in the cited material [n];
   final price, per-layer rates and caps are computed in code.
6. **DM** (category deals, owner only): conclusion -> checked / not checked (every source named) -> steps (which gift card
   and where, which card, which portal, which offer to activate, where to order) -> details (per-layer formula + source +
   date, risks, 1-2 alternatives, source links). Unreadable card offers say which app screen to check.
7. **Scheduled tracking**: `deals.track` / `untrack` / `tracks` (`deals-buy-track.md`).
8. **Continuous learning**: KB / method KB / slang table are queried live each time; adopted web / merchant-page material is
   written to `deals_raw` (source `buy-web`) and ingested after the extraction pipeline verifies its source.

## Build vs. buy

- Candidates: (1) price trackers (Keepa, camelcamelcamel, RFD alerts); (2) portal extensions (Capital One Shopping, Rakuten);
  (3) paid "deep research" services; (4) custom: reuse existing sources / comparison / runner; the model only proposes, code
  verifies sources and computes prices.
- Maintenance: (1)(2) are active but cover a single layer, don't understand gift card + card + points stacking and cite
  nothing; (3) answers can't be checked number by number.
- Licence: (1) sites forbid bulk scraping; (2) closed-source extensions.
- Security: (2) needs an extension with shopping history; (3) sends paid-community content to a third party; (4) is
  read-only with material on local hosts / the NAS, scrubbed before any cloud call.
- Decision: custom - "every number cited", "final price computed in code" and "unreadable offers say where to look" exist
  nowhere off the shelf; sources and comparison already exist.

## Source of truth

- List prices come from merchant pages, cashback from portal pages, gift cards / card offers from the official pages / forum
  posts in the registry; every layer says when it was read. Registry entries older than `[registry] stale_days` are flagged
  "needs re-check" in the DM. Tracking subscriptions query live when due.

## Derived facts

- Tax computed from `[[tax]]`; points valuations only from `deals_portals.toml [[points]]`; "read X days ago" computed from
  record time (household time zone).
- Model generations are not hard-coded: products are matched by `[[product]]` aliases + spec; if the official store no
  longer sells a model, price it from channels in the material that still do.

## Agent fallback

- The model only judges which tactics stack: local Qwen first (local when possible), escalating to Codex -> agy -> Claude on failed
  checks / unavailability (each tier leaves at most `MODEL_LATER_S` for each of the next two; with 4 tiers before month end
  the last is only a backup); all failing -> downgraded DM: code builds a baseline path from the material (lowest list price +
  highest portal) and states that no stacking plan was produced; never invent tactics.

## Change / failure handling

- Merchant API change / 403: that source is recorded as not checked and named in the DM; update `[[price_source]]`.
- Gift-card swap list changed: update the registry's `swap` and check date; only registered entries count as "confirmed
  swappable", new chat claims are only leads.
- Owner's cards unknown (`[wallet]` empty): phrase as "if you have card X" and remind the owner to tell Elsa.
- Subscriptions too noisy: tune `[track]` thresholds; failed pushes retry next hour, unknown outcomes are never re-pushed.
