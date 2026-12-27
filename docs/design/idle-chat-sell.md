# One-message selling: photos + one sentence in the Elsa DM -> finalized in chat -> handed to Muse only on approval

> Feature card `idle-chat-sell`; code `src/gideon/idle/sell*.py` (graph: `idle-sell-graph.md`), wired in `services/feishu_bot/bot.py::_idle_sell`;
> the publishing second half reuses `idle-publish.md`. Replaces the earlier "put photos on the NAS" approach.

## Flow

1. **Receive photos**: the owner sends photos in the Elsa **DM**. Images only -> inbox
   (`<state>/feishu/sell_inbox.json`, 30 min, a reaction only); images + a selling sentence (or photos first, words later) -> start an item.
2. **Recognize the request**: the owner's words and context go to the Feishu-side model first, which picks an action (start, hold photos, revise, publish…). Without photos it asks for them.
   Entry guardrails and the system bot: `idle-chat-sell-entry.md`.
3. **Register**: `parse_price` extracts a CAD price from the words (`800 加币 / $800 / 卖 800`; RMB / USD -> refused, asks for CAD; an original purchase price doesn't count); `parse_floor`
   extracts "底价 N" (floor; unset if not given). The item is registered directly as `chatting` in `gideon.idle_item` (migration 0023); photos are downloaded from Feishu as originals and stored
   **locally on the server** at `<state>/idle-photos/<item id>/01.jpg…` (never via the NAS).
4. **Write copy**: `idle-sell-compose` writes short selling points, use cases and value from photos and words; placeholder wording or a privacy-gate rejection triggers a rewrite (`idle-sell-write-graph.md`, on copy that can't be written).
   "我觉得 20" (I think 20), "20 左右" (about 20), "20?" are intended prices; the words go into `chat.price_note`. With no price, or when asked to check the market, the server's `idle-run` records a reference price and basis in `chat.price_research`, keeping any intended price.
5. **Full preview** (`preview_text`, assembled by code, sent as one Elsa DM with photos attached in order): version, destination, title, price, category, condition,
   pickup line, full description, photo count, floor (owner only), and why it can't be published yet.
6. **Revise back and forth**: revisions can come before a publish request. "don't post photo 1 (my foot is in it), just photo 2, go ahead" deletes the photo and sends a new preview first,
   then freezes the new version only if public content is otherwise unchanged and it is one explicit instruction from the owner. "改价 780 然后发吧" (price 780, then post) changes the price first and asks to check the new version.
   "好" (ok) only triggers a follow-up question. With several items being finalized, reply to the specific preview.
   The degraded path uses `classify` (see also `idle-chat-sell-addressed.md`). Quoted or questioning approval words only get a follow-up question.
7. **Approval = freeze** (`approve`): approval must point at the latest read-back version with a matching content fingerprint.
   Read-back: text / `a` elements (URLs split out by Feishu) in the same line are rejoined before comparing (`readback_blocks`). Replying to an unread copy of the current version -> "这条预览没读回,我重发一版" (not read back, resending),
   resending under a key derived from that message (`resend_unread`); old versions are still called old previews.
   Publishing must reply to the latest preview. Replays and photo-deletion questions never trigger publishing. After privacy and content checks, `chat.approved = {version, fp}` is recorded.
8. **Publish** (`idle-publish.md` state machine): `publish.start` compares the fingerprint again (mismatch -> parked for a fix, never published); photo push reads local photos; a Muse review
   that isn't OK (changes / unclear) -> `reviewing -> chatting`, the new version contains Muse's clean changes plus its words (`back_to_chat`), and the same round's
   `sell.tick` sends the new preview; publishing only after the owner approves again. Muse reviews once (`chat.muse_reviewed`); after re-approval photos are pushed and it publishes directly.
9. **Done**: the link + title / price / photo count (`PHOTOS:`, `check_listing`) are read back and compared with the final draft; a listing card with the link goes out via Elsa DM.

## Guardrails (code)

- Only the owner's DM (`actor.id == alex` and p2p); images in groups / from others are ignored.
- Listings and previews use `public_pickup`. Revision exceptions are recorded per field with the owner's words; `deal_pickup` never enters a listing.
- Intended prices are extracted from the words. The floor is visible only to the owner.
- Code confirms the pickup snapshot; after config changes the owner must see the new version.
- Preview not sent -> can't be approved; `idle-run` resends every round; DB writes carry a rev gate (`expect_rev`); concurrent conflicts skip the round.
- DB unreachable -> other conversations aren't blocked.
- Photo-only removals ("去掉第 N 张", drop photo N) are done by code (`drop_only`, no model); added photo filenames continue from the highest existing index.
- Floor-only changes: no version bump (the floor isn't in the listing), but the preview idempotency key includes the floor, so a new message is still sent. "底价10块" (floor 10) is written by code directly; `code_action` is the fallback in preview threads.
- Prices: explicit CAD first; if another currency appears, bare `$` / "刀" / "块" (bucks) / "卖 N" (sell N) aren't accepted; "降到 780" / "改780" (drop / change to 780) are recognized (not before units / model names); "不要改成 780" (don't make it 780) doesn't change the price (`NEG_PRICE_RE`); price-only changes are done by code, never adopting the model's price.
- One message (all ids in a batch, `chat.srcs`) registers one item (except when withdrawn after failed photo downloads).
- Photos from non-selling image messages go to the inbox; the text goes to the normal conversation.
- Redelivery / reruns: empty records restart; batch-rerun words revise and new photos are added; message ids go into `chat.edit_mids` in the same write as the change; dedup never touches the inbox; photos not added stay in the inbox.
- `chat.previews` isn't truncated; a reply to a preview of an item no longer being finalized -> said honestly, never applied to another item. `sell.tick` skips items whose photos aren't stored yet.

## Existing options evaluated

- **Candidates**: (1) idle-listing's NAS folder + card review (rejected: photos must go to the NAS first); (2) Marketplace's built-in Meta AI drafting (manual work in the FB app);
  (3) a code state machine on the existing Elsa connection, images via Feishu's message-resource API.
- **Maintenance / license**: (3) uses only Feishu APIs already in use and the existing runner / publishing state machine; no new dependencies.
- **Security**: images stay local on the server; the floor never reaches the listing / Muse; approval decided by code.
- Conclusion: build (3).

## Source of truth and periodic checks

- The single source of truth for items / versions / approvals / photo paths = NAS DB `gideon.idle_item` (`draft.chat`); photo files in the server's `<state>/idle-photos/`.
- Log: `~/.local/state/gideon/logs/idle-run.log`.

## Deriving facts that change

- Inbox lifetime `INBOX_TTL`, photo cap `MAX_PHOTOS`, category / condition enums `CATEGORIES` / `CONDITIONS` live only as constants in `sell.py`.
- Without a given price the suggestion is researched fresh each time (`research.investigate`).

## Agent fallback

- Copywriting fails -> item stays chatting with todo=compose, can't be approved; after 3 failures in a row Alex is told (same section as above).
- Revision fails -> version unchanged, reply "这次没改成,可以再说一次" (didn't change it, try again).
- Research comparison omits private info and the floor; without a credible reference the intended price is kept.

## What may change / what to do on errors

- Muse's publish "Allow" prompt is verified and tapped by Gideon via `muse.approve` (`muse-approve.md`).
- Errors: previews / approvals / versions are per the DB (`run.py show <id>`); unknown publish outcomes follow idle-publish's red-card check, never resent.
- Operations: `run.py sell --real`.
