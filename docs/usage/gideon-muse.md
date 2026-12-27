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
- Pitfalls: write op, held in Feishu until Alex clicks the confirm card; translate Chinese to English first; failed with 〔手机忙〕 = phone busy, untouched, retry later; Muse won't open / logged out / draft present = failed, not sent; unknown = sent but unread, ⛔ don't resend; non-Alex requests fail.
- Related: gideon-muse/aura-ui-ids, gideon-muse/muse-publish-facts, gideon-muse/muse-photo-attach

## muse.approve
- Summary: Verify a Muse approval sheet, Allow
- Purpose: When Muse shows Allow / Deny for publish / renew / expiry lookup, Gideon checks it against Alex's finalized content and taps it itself (usually the idle-run selling job). A price change is tapped only if Alex confirmed the new price (kind=price); nothing else unconfirmed (delete etc.) is tapped. Alex only.
- Asks: 「Muse 在等批准,你核对一下帮我点」(Muse awaits approval, check and tap)「刚定稿的那件 Muse 要允许,点一下」(allow the just-finalized item)
- Params: kind = publish / renew / read (lookup) / price (only the price may change; "new price" = price); publish: title + price; price: price + title or link (link wins); renew: title; optional description, photos (1-10), ref (idle-xxxxxxxx), category, condition, link, price (CAD); mismatch = deny (default) / skip (tap nothing).
  e.g. {"kind":"publish","title":"Clip-on lamp","price":"15","photos":1,"ref":"idle-941539d0"}; price change {"kind":"price","title":"Clip-on lamp","price":"9","mismatch":"skip"}
- Returns: decision = allow (matched, tapped, sheet gone, Muse continued) / deny (mismatch, Deny tapped, reasons lists diffs) / skip (different / unrecognized / chained; untouched, Alex must look) / none (no sheet); gone = sheet disappeared; continued = Muse replied on; card = sheet summary.
- Pitfalls: write op; failed with 〔手机忙〕 = check-in window, phone untouched; unknown = tapped but unread, ⛔ don't tap again (same request_id replays the original result); ⛔ never tap "Always allow".
- Related: gideon-dev/muse-approval-sheet-auto-click, gideon-muse/aura-ui-ids
