# Deals · portal comparison: which cashback portal pays most at a given merchant right now

> Feature card `docs/features/deals-kb.md`; registry `config/deals_portals.toml`; code `src/gideon/deals/portals.py` (registry /
> merchant and country / ranking / answer / exit check), `portalread.py` (read-only fetch / per-portal parsers / cache);
> table `0027_deals_portal_rate.sql`; wiring `connectors/deals.py` (deals.search), `gate.py` (deals gate); tests
> `tests/test_deals_portals.py` (fixtures `tests/fixtures/deals_portals/`).

Requirement: "I'm shopping at walmart.ca - which cashback site pays most right now?", minding that Canadian and US sites
differ (some offers are for .com, not .ca). Read-only: never activate or order on the owner's behalf.

## Flow

1. **Recognise** (`portals.wanted`): "which cashback portal is highest", a domain plus a cashback word, or a bare domain
   ("what about amazon.com"); a follow-up right after a comparison (the code answer carries the comparison marker) also counts
   (`followup`; recognised by the gate's `is_deals` and `params_for`). A merchant name + cashback word without a domain
   doesn't count - that goes to the offer KB.
2. **Country by domain** (`targets`): walmart.ca and walmart.com are two merchants; just "walmart" -> both countries listed
   separately; the question names a country -> only that one; unlisted domains still work (.ca = Canada, else US).
   Unrecognisable site -> ask for .ca / .com; never quote a rate.
3. **Each portal** (registry `markets` includes the country; card-linked offers `kind = card` excluded): connected -> read the
   original page - cached rows within `fresh_minutes` (120) are reused, otherwise read live concurrently (12 s per page, 20 s
   total); via -> only the aggregator (cashbackmonitor) relay, listed separately as "not verified on the original page, not
   ranked"; pending -> named as not checked with a reason. Never use another country's rate: portals whose markets exclude the
   country aren't read; a page that can't be matched to the merchant = not read (Capital One Shopping must still show this
   domain in URL or body; a redirect to the other country's site doesn't count).
4. **Fetch** (`fetch_real`): read-only GET, no cookies, https only, same-site redirects only, never follow click / activation
   links (`/shop/deal/`, `/click/`...; page templates containing them are rejected by validation); a same-site redirect to /404
   = merchant not on the portal (Rakuten.com does this). 404 / 410 = not listed; 403 = blocked; timeout = not read this time.
5. **Rank** (`rank`): by realised value - cash = page %; points = page % x registry valuation (cents / point, e.g. Capital One
   Shopping 1, Aeroplan 2), the answer states "points, valued at X cents / point"; fixed amounts (e.g. $6 for a category) are
   not converted and listed separately. Ties: higher other-category rate, cash first. If first place is points, the
   conclusion also reports the best cash rate.
6. **Answer** (`render`, three sections + <= 8 detail lines, passes the plain-language gate, Chinese for the owner; in chat the Q&A exit drops the section labels, and without a
   「结论:」 (conclusion) line `problem` checks the title + first paragraph):
   conclusion = best portal and rate (with category caveats); per portal: name, cash / points (valuation), top / previous /
   other-category rate, excluded categories verbatim, new-user-only flag, when checked ("N minutes ago" for cached); one line
   each for not listed, aggregator relay, not checked / not read; action = log in to the top portal and click through to order
   + stacking hint (`[stack]`, not ranked); links on the final detail line. Long lines are continued by Feishu, never truncated.
7. **Exit check** (`problem`; inside the deals gate, a `ctx.last` carrying `portal` uses only this): every portal named, the
   queried domain stated, numbers only from the code answer / readings, links only to pages actually read, the conclusion
   names first place (if nothing was read it must not claim a best option), no other-country portal (after removing the
   stacking hint and home-country portal names), never claims to activate / order. One rejection -> the code answer. If the
   result exceeds the tool size limit, condition text is trimmed first (`fit`) and the answer is checked against the copy the
   connector stored.
8. **Who reads live**: entry points where the owner asks directly (Elsa chat / local CLI, as live search); public MCP / others
   only get sufficiently fresh cached readings.

## Portal status (see registry `how`)

- Read directly: Rakuten.ca, Great Canadian Rebates, Capital One Shopping (separate walmart.ca page), Rakuten.com,
  cashbackmonitor (aggregator).
- Relayed: TopCashback / Mr. Rebates (403), BeFrugal (page can't isolate the merchant); not connected: Aeroplan eStore, Blue
  Rewards Shops (login required), Swagbucks US / CA (JS-rendered).
- The owner's "bluepoint" is presumed to be Blue Rewards Shops (Blue Points, formerly AIR MILES Shops); the registry note says
  this awaits confirmation, and the answer says so too.

## Build vs. buy

- Candidates: (1) use aggregators like cashbackmonitor as the answer; (2) browser-extension comparison (Capital One Shopping /
  Honey / Cashback Monitor); (3) headless browser (Playwright) rendering each portal; (4) custom: registry + static-page parsers
  + code ranking.
- Maintenance: (1) US portals only, the page description lists just the top few, no Canadian sites; (2) runs in a browser and
  exposes browsing history to a third party; (3) needs a resident Chromium on a small-memory server.
- Licence: Playwright Apache-2.0; (1)(2) are websites / closed-source extensions.
- Security: (2) reads all browsing; (3) runs portal scripts and may trigger tracking; (4) GETs only registered merchant pages,
  no cookies, never follows activation links.
- Decision: custom - "country by domain, never answer .com for .ca", "relays aren't ranked" and "every portal named" are
  code-checked rules no existing option has; the aggregator is reused only as a relay source.

## Source of truth / derived facts

- Truth = each portal's own merchant page; the table (`deals_portal_rate`) is a copy of readings, each row with page URL and
  read time, append-only (which makes it the rate history). Read on demand, reused for two hours; answers say when checked.
- "Fresh" = read within `fresh_minutes`; times in the household time zone (tzdata). Points valuations are registry
  assumptions; changing them changes the ranking (locked by tests).

## Agent fallback

- No model here: recognition, fetching, parsing, ranking and the answer are code. Unrecognised page (redesign / wrong
  redirect) -> that portal is "not read"; never ask a model to guess rates from HTML (a wrong guess is worse than none). Nothing
  read -> the conclusion says so. Invalid Elsa rewrite -> the code answer.

## Change / failure handling

- Portal redesign: parser fails -> the answer names it as not read; fix the parser in `portalread` + refresh the fixture;
  alerting on repeated failures isn't built yet.
- Portal returns 403 / needs login: set status via / pending + why; reading with a logged-in session needs the owner's decision.
- Adding a merchant: `[[merchant]]` with domain, country, aliases; add slugs where the page name differs from the domain.
- Valuation change (e.g. Aeroplan devaluation): edit `[[points]] cents`; answers state the valuation.
- Rates changing several times a day around Black Friday: lower `fresh_minutes`; an unreachable DB / missing table only warns
  and live reads continue.
