+++
id = "idle-listing"
title = "Idle-item registration + pricing research + listing drafts"
summary = "Elsa registers idle items (original price in RMB/CAD converted with the FX source recorded) -> scheduled job researches FB/Kijiji/Craigslist/eBay sold prices -> a Marketplace listing draft card (approve / revise) goes to the owner for review; state lives in the NAS DB."
expert = "gideon-dev"
paths = ["src/gideon/idle/[!bk]*.py", "services/idle_run/**", "src/gideon/connectors/idle.py", "src/gideon/connectors/muse.py", "src/gideon/dev/backlog_sql/0013_idle_item.sql"]
design = ["docs/design/idle-listing.md"]
tests = ["tests/test_idle.py", "tests/test_muse.py", "services/feishu_bot/test_cardconfirm.py"]
+++
- Code verifies comparable sources and numbers, then prices by sold, asking, then official prices. Too few samples -> no suggested price.
- FX from Frankfurter (ECB) for the day; value / date / source URL stored; no rate -> registration refused.
- Listings use `public_pickup`; `deal_pickup` is blocked by the public-copy privacy gate. Both live in `config/idle.toml`.
- The state flow lives only in `store.FLOW`; buttons accept only the owner, the item must still be drafted, repeat taps rewrite nothing. Buyer replies are separate.
- Publishing after approval: see card `idle-publish`.
- Elsa revision approval must reply to the latest read-back preview. See `docs/design/idle-chat-sell.md`.
- The public MCP (Muse tier) reuses `idle.floor_check` (yes / no only) and `idle.scrub_text`; see `docs/design/public-mcp.md`.
- Revise loop (`idle/revise.py`): owner replies in the card thread -> rewrite title / description (price only from stated numbers, privacy gate) -> revising->drafted, new card; on failure state is unchanged. See the design page.
- Muse write capabilities (`connectors/muse.py`): `owner_confirm` only sends a Lark confirmation card (no duplicates on resend); `record_sale` only allows listed->sold, with read-back.
