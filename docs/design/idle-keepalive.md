# Idle listing keepalive: check expiry -> Muse renews -> read back; suggest price drops when nobody asks

> Feature card `docs/features/idle-keepalive.md`; code `src/gideon/idle/keepalive*.py` (graph: `idle-keepalive-graph.md`); migration `0022_idle_keepalive.sql`;
> earlier stages: `idle-listing.md` / `idle-publish.md` / `idle-buyers.md`.

## Division of labor

Muse acts (renewing and repricing are taps it makes on Marketplace); Gideon guards: when to renew, whether a renewal was read back, and whether to drop the price are decided by code;
price drops happen **only** after an owner tap. Gideon talks to Muse via `muse.chat` (executor receipt + archive in `gideon.muse_turn`) and looks back via `musechat.peek`.

## Each round (`idle-run` every 15 minutes, after the buyer stage, under the same lock)

`keepalive.tick` runs only with listed items; a failing step / item doesn't block others:

1. **Resend cards**: unsent cards in `draft.keepalive.notices` are resent under the same key (cleared only once a message_id is received).
2. **Status check** (one read-only question, local 9–21): each item every `CHECK_GAP` (20 hours); items awaiting read-back (renewal claimed / price change approved)
   every `VERIFY_GAP` (1 hour); at least `VERIFY_GAP` between questions. At most `MAX_ITEMS` per question, least recently checked first (the 9th waits for the next round).
   `status_prompt` asks for `REF / STATUS / EXPIRES / PRICE / RENEW` per item; `parse_status` only accepts asked refs and
   `STATUS ∈ ACTIVE / SOLD / EXPIRED / REMOVED / UNKNOWN`; an unrecognized item is ⛔ never guessed: raw text goes to Alex at most once a day and it isn't renewed this round.
   Not sent (check-in window / phone held) -> retry with a new id after 30 minutes; incomplete / awaiting approval -> peek back within 6 hours (⛔ never resend); awaiting approval -> `muse.approve` kind=read.
3. **Read-back** (during status checks): renewal `claimed` -> live with an expiry later than before the renewal (if the pre-renewal expiry was unreadable: Renew present at send time and gone now counts,
   see `idle-keepalive-noexp.md`) -> `done`; nothing within `VERIFY_MAX` (48 hours) -> red card "renewal not read back", and this period is ⛔ never renewed again. Price change `approved` -> the read price equals the price Alex approved
   -> record `keepalive.price_cad` (later "current price" uses it); mismatch for 48 hours -> red card. One-time alerts too: Muse says SOLD / REMOVED (⛔ Gideon never changes state
   itself; sales go through record_sale requests); expired without Renew and unreadable expiry (normal): see `idle-keepalive-noexp.md`.
   **Price changed on the platform** (by Alex): the record follows the current price, see "Price changes on the platform" in `idle-keepalive-noexp.md`.
4. **Renewal** (write): status <= 20 hours old, live or expired, and Marketplace offers Renew or the expiry is within `RENEW_AHEAD_DAYS` (2) ->
   **persist `renew.state=sent` first, then call** `renew_prompt` (renew once; ⛔ never edit, relist or contact buyers; reply `RENEWED / EXPIRES`
   or `CANNOT:`). Explicit executor failed -> retry with a new request_id, red card after `RENEW_TRIES` (3); unknown / crash at sent -> `unknown` red card,
   ⛔ never resent; `CANNOT` -> red card asking Alex to tap Renew; awaiting approval -> `muse.approve` kind=renew (mismatch -> deny -> failed red card); anything else is only `claimed`, awaiting step 3's separate read-back.
   A period (by pre-renewal expiry) already renewed / failed / unknown is ⛔ never requested again; unreadable expiry and explicit failures (executor failed / CANNOT) are held off by `RENEW_COOLDOWN` (3 days);
   **renewals that may have succeeded** (`unknown`, or Muse said renewed but read-back timed out = `failed` + `unverified`) are ⛔ never released by cooldown: renewal is requested again only after reading
   a real expiry later than that period's (if that period's expiry was unreadable, only Alex can release), or after Alex confirms it failed via `services/idle_run/run.py keepalive-release <id>` (records `renew.released_at`,
   consumed by the next renewal). The request_id carries a per-round `round` (`idle-renew-<id>-<period>-r<round>-<tries>`) so renewals never hit old receipts. If, while waiting to retry a failure, it no longer needs renewal (sold / removed) -> `cancelled`.
5. **Price-drop suggestion** (local 9–21, latest status read within 40 hours and live): last activity (keepalive start, publishing, price read-back, buyer conversation `idle_convo`,
   Muse request, last suggestion, Alex's decline) >= `STALE_DAYS` (7) days ago -> re-research the market price (`research.refresh_market`: re-search with the model and queries identified before listing,
   model reads prices, code verifies, `pricing.suggest`; on failure the pre-listing research is used and the card says so) -> `suggest_price`: current price minus `DROP_RATIO` (10%)
   rounded down; use the market price if lower; ⛔ never below the floor. Create an `idle_ask` request (kind=`keepalive_price`) + card (current price, suggested price, floor "only visible to you",
   market price with source links, buttons "降到 C$X / 先不降" (drop to C$X / not yet) handled by `buyers.handle_action`; an unsent card is resent by this stage with the market price, buyers adds no generic card). A request created but not recorded on the item -> claimed next round
   (pending / approved both), ⛔ never a second one. Already at the floor -> one "already at floor" card, no request.
   - Approved -> the buyers relay sends `OWNER DECISION … APPROVED. Alex wants the listing price changed to X CAD`; Muse replies OK ->
     `suggest.state=approved`, step 3 reads back the price; for a price-change approval dialog see `idle-relay-approval.md`. Relay failures (refused / failed / unknown) already got a red card from buyers.
   - Declined -> the relay records `relay.state=skipped` and ⛔ does not bother Muse (no buyer to turn down); look again after `STALE_DAYS`.

**Platform reminders → keepalive** (Marketplace Assistant's "Have you sold this item?": not treated as a buyer, answered from the record and triggers one check): see `idle-keepalive-assistant.md`.

Cadence constants live only in code (`CHECK_GAP` / `VERIFY_GAP` / `RENEW_AHEAD_DAYS` / `STALE_DAYS` / `DROP_RATIO` …).

## Operations

`bin/gideon-python services/idle_run/run.py keepalive --real`: run one round of this stage; state in
`draft.keepalive` via `run.py show <id>`; cadence state `~/.local/state/gideon/idle-keepalive.json`.

## Off-the-shelf evaluation

- **Candidates**: (1) official FB API (no renewal / repricing for individual sellers); (2) third-party auto-renew tools / extensions (hand over the FB login, ToS risk, paid); (3) Gideon browser automation (stored login); (4) Muse + `muse.chat` / `peek` + confirmation requests.
- **Maintenance**: (4) relies on Muse's KEY: format; unrecognized -> owner. **License**: no new dependencies. **Security**: no third parties; floor never in prompts; price drops only after a tap.
- Conclusion: build a keepalive state machine on `muse.chat` and buyer requests.

## Source of truth and periodic checks

- The single source of truth for status / renewal / suggestions = NAS `gideon.idle_item.draft.keepalive`; price-drop requests = `gideon.idle_ask` (kind=keepalive_price);
  messages to Muse = `gideon.muse_turn` (rid `idle-ka-*` / `idle-renew-*`). Log `~/.local/state/gideon/logs/idle-run.log` (`keepalive:` lines).
- Periodic checks: `keepalive.renew.state` failed / unknown; `status.at` stale for 2+ days.

## Deriving facts that change

Expiry is only what Muse reads as `EXPIRES` each time (never inferred as "N days after listing");
unreadable is normal (`idle-keepalive-noexp.md`). "Nobody asked" is judged by `idle_convo.seen` / `idle_ask.created` in the DB.

## Agent fallback

Status checks / renewals / read-back don't call a model; all parsed by code via KEY:. The market price in suggestions comes from `research.refresh_market` (runner, call site registered as
`idle-research`); all three tiers fail -> the pre-listing research is used and the card says "re-research failed this time".

## What may change / what to do on errors

- If Marketplace offers only "relist" instead of Renew after expiry: Muse replies CANNOT per the prompt -> red card to Alex (⛔ never auto-relist, to avoid duplicate listings).
- Reply format changes: ask via `muse.chat` first, then update `status_prompt` / `parse_status`.
