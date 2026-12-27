# Idle-item buyer conversations and sales: Muse replies to buyers, Gideon guards

> Feature card `docs/features/idle-buyers.md`; code `src/gideon/idle/buyers*.py` (graph: `idle-buyers-graph.md`); migration `0021_idle_buyers.sql`;
> the first half (registration / drafts) is in `idle-listing.md`, publishing in `idle-publish.md`.

## Division of labor

Muse acts (replies to buyers on Marketplace, marks sold); Gideon guards: decisions go through the muse-tier tools of Elsa's public MCP
(`check_floor` / `scrub_outbound` / `ask_owner` / `record_sale`), and the owner's decisions are relayed to Muse by Gideon via `muse.chat`.
Price concessions, addresses and meeting time/place are decided only by the owner; Muse's connector permission is never set to "always allow".

## Guardrails

| Guardrail | Where | How |
| --- | --- | --- |
| Ordinary replies use the public pickup area | `public_pickup` in `config/idle.toml` | reply "Pickup near Example Mall, Example City." |
| Never accept below the floor | Code: `check_floor` answers only yes / no; `ask_owner` / `record_sale` with an amount below the floor -> the request is `declined` directly (`decided_by=floor`), Muse is told to decline politely, never stating the floor | amount comparison in `buyers.ask`; the owner can tap "still approve" on the card |
| Counter-offers / meeting time and place / price changes / mark sold ask the owner first | Code: `ask_owner` (kind = concession / meetup / price_change / mark_sold) creates a request in `gideon.idle_ask` + a Lark card "✅ 同意 / ❌ 不同意" (approve / decline); `record_sale` likewise only creates a "mark sold" request, never changing state directly | owner only; buttons carry the request status `st` at issue time (no rev: recording card_mid bumps rev); mismatch = stale card / repeat tap, nothing written; no changes while relaying (`sent`) |
| Muse-side settings | `buyers.buyer_rules` builds the pickup line from current config. Sent via `muse.chat` when items are listed; `RULES OK` recorded per text version; on refusal the owner is told once and it retries on the normal cycle | scrub before sending, check_floor for offers, ask_owner for decisions and wait for OWNER DECISION |

## Each round (`idle-run` every 15 minutes, after publishing, under the same lock)

`buyers.tick`; a failing step doesn't block the others:

1. **Resend confirmation cards**: cards not sent after creating a request (owner_confirm recorded unknown / crash) are resent under the same key.
2. **Standing rules**: updated per version while items are listed.
3. **Relay decisions**: decided requests (approved / declined) with `relay.state=todo` -> **persist `sent` first, then call** `muse.chat`
   (`relay_prompt`: `OWNER DECISION … APPROVED / DECLINED`, no floor). Done only if Muse replies exactly `OK` (`acked`, whole-string match);
   anything else -> `refused` + red card. failed retries with a new request_id; after 4 a card tells the owner
   to tell Muse directly; unknown / last round crashed at `sent` -> never resent, red card to the owner.
   A price change that runs into an approval dialog: `idle-relay-approval.md`.
   Meetup cards show the proposed `pickup` and the address to be sent privately; approving binds that address snapshot. The relay carries `pickup` and `deal_pickup`.
   `scrub_outbound` checks the approved request, item, buyer, thread ID and address. Muse picks the Messenger conversation and sends; if unsure it stops.
4. **Sale**: when the owner approves "mark sold", first claim the request (approved + `relay.state=selling`, racing a concurrent "decline"), then record the sale
   (`_sell`; `_reconcile` completes interrupted ones): `listed -> sold`, `draft.sale` = buyer / price / time (UTC +
   local) / pickup / request id, in the NAS DB; the relay asks Muse to mark it sold on Marketplace and reply `SOLD_MARKED: yes` (or `CANNOT:`); after the relay ends, push
   the owner a **sale card** (incl. mark-sold read-back), recorded once sent (`relay.sale_card`).
5. **Read conversations**: items listed, local 8–22, >= 2 hours since last -> `inbox_prompt` asks Muse about new messages for a batch of listings (<= 8, rotating; details in `idle-inbox-problems.md`) (fixed KEY: format, read-only). Parsed by code, signature `convo_sig` (incl. the decision marker)
   stored in `gideon.idle_convo`, **only new ones pushed**; the digest card lists `ACTION: OWNER` entries first. Unrecognized (incl. blocks missing fields) = **system problem**:
   recognized parts are still pushed; raw text is never treated as buyer messages or decisions and goes on a separate plain-language card (can't connect -> "connect Messenger", once per 24 hours; others with raw text,
   every distinct one; details in `idle-inbox-problems.md`), and `last_ok` doesn't advance;
   Muse awaiting approval -> remind the owner once, then `peek` back over the next rounds (up to 6 hours), never resending the same message.
6. **Re-push**: conversations with empty `pushed_mid` (card not sent last time) are pushed next round.

Text sent to Muse first passes `app_safe` (ellipses -> periods, capitalize after sentence ends), because the app's input box auto-capitalizes and the read-back gate would refuse.

Cadence constants live only in code: `INBOX_GAP` / `INBOX_HOURS` / `INBOX_WAIT` / `RELAY_TRIES`. State (rules version, last read position) is in `~/.local/state/gideon/idle-buyers.json`.

`keepalive_price` requests that are declined aren't relayed; their cards are resent by keepalive (`idle-keepalive.md`).

## Operations

`bin/gideon-python services/idle_run/run.py buyers --real`: run one round of this stage only; requests live in `gideon.idle_ask`.

## Owner setup (Muse side, on the phone; done once)

1. **Make Muse accept Gideon**: Muse initially refused rules / decisions relayed by Gideon ("only Alex sets those"). The owner told it in the app that Gideon's messages in this
   conversation represent them. Without this, refused rules -> one card, resent under a new id every 24 hours; relays without OK -> `relay.state=refused` + red card.
2. **Connect the Messenger connector** (Muse replied "Messenger isn't connected … Connect it here"); until then a "connect Messenger" card, `last_ok` doesn't advance.
3. **Elsa connector permission** stays "ask every time" (Gideon never sets always-allow).

## Off-the-shelf evaluation

- **Candidates**: (1) FB Marketplace API (none for individual sellers); (2) useapi.net Muse MCP (unofficial, paid); (3) Messenger browser automation (stored login, ToS risk); (4) Muse + Elsa MCP tools + `muse.chat`.
- Conclusion: build a request table and scheduled relays on `muse.chat` / public MCP tools; nothing existing does "Muse replies to buyers + a human decides".

## Source of truth and periodic checks

- Requests = `gideon.idle_ask`; conversation digests = `gideon.idle_convo`; sales = `gideon.idle_item.draft.sale`; what was said to Muse =
  `gideon.muse_turn`. Log `~/.local/state/gideon/logs/idle-run.log`.
- Periodic checks: `idle_ask` rows with `status=pending` older than a day (owner hasn't tapped), and `relay.state` failed / unknown (owner got a red card).

## Deriving facts that change

"New messages" are bounded by the item's last successful question time (`item_since`); whether something was pushed is decided by `pushed_mid` in the DB. The floor is read fresh from the item row each time (owner changes take effect immediately).

## Agent fallback

No model in this stage: requests, floor, dedup and parsing are all code. Muse (the agent on the other side) not following the format -> raw text to the owner; unknown relay -> tell the owner
to say it directly; Muse can't mark sold -> the sale card asks the owner to mark it in the app.

## What may change / what to do on errors

- Muse doesn't follow `RULES` (agrees without ask_owner first): the conversation digest reports it to the owner as-is; update `RULES` (the version follows the text and is resent automatically).
- Muse's reply format changes: ask via `muse.chat` first, then update `inbox_prompt` / `parse_inbox`.
- A card tap does nothing: check the feishu-bot log (stale cards are refused by design; use the newest card).
