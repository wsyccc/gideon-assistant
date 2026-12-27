# Idle-item registration + pricing research + listing drafts

## Flow

1. **Materials**: photos / videos go into NAS `/volume1/家/闲置/<item>/` (`media.py` lists folders read-only over the fixed `ssh nas` and pulls the first 4 images for recognition; folder names containing `..` are rejected).
2. **Register**: Elsa calls capability `idle.register` (item, original price + RMB/CAD, condition, optional floor price, folder). The original price is converted to CAD at **today's** Frankfurter (ECB daily reference) rate; rate value / date / source URL are stored in the record's `fx`; no rate -> registration refused. Table `gideon.idle_item` (migration 0013), status `registered`. This is the old registration path (images must already be in the NAS folder), ⛔ not consignment:
   chat with pictures / "sell this for me" goes to `idle-chat-sell.md`, and that turn's model can't see `idle.register`. In consignment, original price and asking price are kept apart.
3. **Pipeline** (scheduled job `idle-run`, every 15 minutes on the server, `services/idle_run/run.py run`):
   - identify (model + images) -> code builds 5 queries (FB Marketplace / Kijiji / Craigslist / eBay sold / official site) -> private SearXNG search -> model reads prices -> **code verification** -> `pricing.suggest` -> status `researched`;
   - draft (`draft.build`) -> `drafted` -> one card via Elsa DM to the owner (`notify.toml` category `idle`).
4. **Review**: card buttons "✅ 同意 / ✏️ 改一下" (approve / revise) -> `approved` / `revising`. Taps accepted only from the owner and only while still drafted (repeat taps say "already handled" and rewrite nothing).
5. **Publish** (see `idle-publish.md`): after `approved`, each `idle-run` round advances one step: push photos to the phone's album -> Muse review ->
   (owner decides on edits) -> Muse publishes -> link read back and verified -> `listed`.

## Pricing rules (`pricing.py`, all code)

>= 2 sold prices -> their median; else >= 2 asking prices -> median × 0.9; else official price only -> official × condition factor × 0.6, flagged "low confidence"; none -> no price, no draft. Cap: not above original price / official × 0.9. Rounding: >= 50 rounds to 5. Floor = owner's, else list × 0.85; owner floor above list price -> list raised to floor × 1.1 with a warning. Range = 25th–75th percentile of comparables.

## Guardrails

- `public_pickup` in `config/idle.toml` is used in listings and ordinary replies, default "Pickup near Example Mall, Example City."; update this config when moving; the city comes from the part of `deal_pickup` after the comma. The real address is sent privately only with a meeting approval for a specific buyer, see [buyer conversations](idle-buyers.md).
- Marketplace titles and descriptions highlight selling points, use cases and value supported by photos and the owner's words. Missing info is omitted; model output with placeholders or private info falls back to the template. The deal address is stripped from research and revision text before it reaches a model.
- The floor price on the card is marked "only visible to you"; the listing body (for FB) never contains it.
- Muse handles buyer replies / publishing, Gideon guards them (`idle-buyers.md`); price / address / time are the owner's call.

## Operations

- Manual: `bin/gideon-python services/idle_run/run.py register|list|show|draft <id> [--real]|run|scan`. Dispatch sessions don't really send cards by default; `--real` sends.
- Failures: one failure doesn't block others; the reason goes to `~/.local/state/gideon/logs/idle-run.log` and the item stays in its state for the next round.

## Existing options evaluated

- FX: Frankfurter (open source, ECB daily rates, no key, MIT) used directly, not self-built. exchangerate.host / central-bank pages need a key or scraping; rejected.
- Search: reuse the existing private SearXNG (`web.search`); no eBay / Kijiji / FB APIs (no public price API for individuals; FB forbids scraping).
- Valuation: no suitable open-source used-price library (all need licensed sales data); median + cap in a few dozen testable lines.
- Publishing to Marketplace: FB has no personal publishing API; delegated to Muse, addressed via `muse.chat`; if Muse can't, it stays pending a fix and publishing resumes once fixed (never fall back to Gideon browser automation: risk-control / ToS risk, stored login state).
- Maintenance: Frankfurter active (ECB updates every business day). License: MIT. Security: read-only public GET, no private data, 10s timeout, 20KB cap.
- Conclusion: Frankfurter for FX, thin self-written layers elsewhere; the model only identifies / reads prices / writes copy.

## Source of truth and periodic checks

- The single source of truth for items, state, research and drafts = NAS DB `gideon.idle_item`; `idle-run` log at `~/.local/state/gideon/logs/idle-run.log`.
- Periodic checks: stuck in `registered` > 1 hour (pipeline broken) or `drafted` > 3 days (owner hasn't reviewed) -> visible via `idle.list`.

## Deriving facts that change

- FX changes daily: take today's value at registration and store value / date / source; never recompute history later. USD prices in research likewise use the research-day rate stored in `research.fx`.
- Market prices change: `research.at` records when; drafts unreviewed for 7+ days are re-researched (`draft <id>`).
- Currencies: CAD / RMB for original prices, CAD / USD / CNY for comparables; comparables in other currencies are dropped and counted.

## Agent fallback

- Identification / price reading: all three tiers (Qwen -> Codex -> Claude) fail -> `ResearchError`, item stays put and retries in 15 minutes; never invent prices.
- Copywriting: failure or privacy-gate hit -> code template (model + condition), card marked "copy used the code template".
- Total search failure: abort likewise, no state change. Registrations: idle-research / idle-draft in `config/agent_uses.toml`.

## What may change / what to do on errors

- Path: `/volume1/家/闲置` must be created in DSM; relocate with `GIDEON_IDLE_ROOT`.
- Card format: cards with buttons must use the legacy structure (schema 2.0 is rejected by Feishu with 230099); future Feishu changes touch only `draft.card`.
- Errors: card sent but DB write failed -> the tap shows an error toast, state unchanged; unknown outcome (`UnknownWrite`) is never rerun — read the DB with `idle show <id>` first.
- Non-item pages in search results reduce accuracy: the card lists every source link for the owner to check.

## Revise loop

Revision cards refresh the pickup line. After moving or updating pickup config, reconfirm with the new card. When chat selling compares market prices, the research model reads item text with contact details removed.

Tapping "改一下" (revise) -> status revising, the draft records `revise_card_mid`. The owner replies with feedback in that card's thread -> `bot._idle_revise` -> `revise.handle_reply`: check sender (owner only), identify the draft (thread / parent message = card id; no "only revising draft + keyword" fallback: new threads without a link are never matched, and drafts whose old button didn't record a card id ask the owner to tap again), `rewrite` (runner chain Qwen->Codex->Claude; the price number must appear in the feedback; copy passes scrub), `transition(revising->drafted)`, send a new card, `update_card` the old card to "replaced by a new version". On failure it stays revising and the owner can reply again.

## Publishing

See `docs/design/idle-publish.md`.

## One-message selling

No NAS, no cards: the owner sends photos + one sentence in the Elsa DM and the draft is finalized in chat (`idle/sell.py`, status chatting; dedup / inbox / currency rules on that page), see `docs/design/idle-chat-sell.md`.
In degraded mode, approval words in quotes or with a question mark ("“发吧”", "可以发布？": go ahead / may I post?) only get a follow-up question, never freezing the draft.
Preview read-back: Feishu splits URLs in the body into `a` elements, so lines are rejoined before comparing (href must equal the displayed URL); a reply to a current version that wasn't read back -> say so and resend under a new key derived from the owner's message (redelivery doesn't duplicate); never refer to the old preview (see step 7 there).
