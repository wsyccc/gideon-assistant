# gideon-muse capability usage cards

> Read at runtime by Elsa / the system bot (injected by code on demand). Format and length are validated by `src/gideon/usagecards.py`; see `docs/design/usage-cards.md`.

## muse.chat
- Summary: Talk to Muse via Meta AI on MI 6
- Purpose: When Alex wants Gideon to talk to Muse (the Meta AI agent that sells on Marketplace): ask it something or relay an instruction. Archived verbatim to gideon.muse_turn. Alex only.
- Asks: 「跟 Muse 说一下降价到…」「问 Muse 那个帖子发出去没」「告诉 Muse 先别回买家」
- Params: text = what to say (required): printable English ASCII, <=1500 chars, no %s or angle brackets < >; ⛔ no address / phone / email / price concessions (blocked by the privacy gate).
  e.g. {"text":"Please lower the price of the desk listing to $80."}
  album / photos (optional) = send pictures too: album must be a Gideon-pushed album Gideon-<id>, photos = expected count (1-10). e.g. {"text":"Here are the 2 photos for ref idle-0a1b2c3d.","album":"Gideon-idle-0a1b2c3d","photos":2}
- Returns: reply = Muse's text; reply_status = done / timeout (partial reply archived; ⛔ don't notify Alex, catch up later via peek) / approval (Muse awaits "Allow"; reply ends with [等待允许:…]) / unmatched (own message not found on screen, reply may not match); truncated = incomplete; suggestions = Muse's tap options, ⛔ never tap for Alex; screen_off=false = screen left on; photos_seen != photos -> unknown.
- Pitfalls: write op, held in Feishu until Alex replies 「做」 (do); translate Chinese to English first; failed with 〔手机忙〕 = phone busy, untouched, retry later; Muse won't open / logged out / draft present = failed, not sent; unknown = sent but unread, ⛔ don't resend; non-Alex requests fail.
- Related: gideon-muse/aura-ui-ids, gideon-muse/muse-publish-facts, gideon-muse/muse-photo-attach

## muse.approve
- Summary: Verify a Muse approval sheet, Allow
- Purpose: When Muse shows Allow / Deny for publish / renew / expiry lookup, Gideon checks each item against the content Alex already finalized and taps it itself; normally called by the idle-run selling job so Alex needn't tap on MI 6. Actions Alex hasn't previewed (price change, delete) are never tapped. Alex only.
- Asks: 「Muse 在等批准,你核对一下帮我点」(Muse awaits approval, check and tap)「刚定稿的那件 Muse 要允许,点一下」(allow the just-finalized item)
- Params: kind = publish / renew / read (read-only lookup); publish needs title + price, renew needs title; optional description, photos (1-10), ref (idle-xxxxxxxx), category, condition, link, price (CAD number); mismatch = deny (default: tap Deny on mismatch) / skip (tap nothing).
  e.g. {"kind":"publish","title":"Clip-on lamp","price":"15","photos":1,"ref":"idle-941539d0"}
- Returns: decision = allow (matched, Allow tapped, sheet gone, Muse continued) / deny (mismatch, Deny tapped, reasons lists the diffs) / skip (different item / unrecognized / chained action; nothing tapped, Alex must look) / none (no sheet on screen); gone = sheet disappeared; continued = Muse replied on; card = summary of the sheet read.
- Pitfalls: write op; failed with 〔手机忙〕 = check-in window, phone untouched; unknown = tapped but unread, ⛔ don't tap again (same request_id replays the original result); ⛔ never tap "Always allow".
- Related: gideon-dev/muse-approval-sheet-auto-click, gideon-muse/aura-ui-ids
