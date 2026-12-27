# gideon-dev capability usage cards

> Read at runtime by Elsa / the system bot (injected by code on demand). Format and length are validated by `src/gideon/usagecards.py`; see `docs/design/usage-cards.md`.

## idle.register
- Summary: Register an item for resale
- Purpose: When Alex says "this is X, bought for N yuan / dollars, sell it" and photos/videos are on the Synology under /volume1/家/闲置/<folder>/. After registration the idle-run job researches pricing and sends Alex a Marketplace draft card to review; ⛔ don't wait for results in the chat. Photos + 「帮我卖」 (sell it for me) in a DM go through a separate code flow (chat sell), not this.
- Asks: 「这是 Sony XM4 耳机,原价 2000 块,帮我挂闲置」(Sony XM4 headphones, paid 2000, list them)「登记一下这个婴儿车,原价 300 刀,底价 150」(register this stroller, paid $300, floor 150)
- Params: name = item (required, Alex's wording); folder = subfolder under the Synology resale folder; price = original price; currency = RMB / CAD (default CAD, CNY = RMB); condition = new / like new / good / fair / parts; floor_cad = floor price in CAD; notes = accessories, defects.
  e.g. {"name":"Sony WH-1000XM4 headphones","price":"2000","currency":"RMB","folder":"耳机"}; {"name":"stroller","price":"300","floor_cad":"150","condition":"good"}
- Returns: id = registration id (for status / Muse later); orig_cad = original price in CAD; fx = rate / date / source; status = registered; note says the scheduled job takes over.
- Pitfalls: FX unavailable (Frankfurter) -> refused, ⛔ never invent a rate, ask Alex for a CAD price; only RMB / CAD; non-numeric or negative price / floor refused; no Synology DB -> refused; unclear outcome after the write ⛔ don't retry, check idle.list first.
- Related: gideon-dev/idle-listing-pricing-verify, gideon-dev/idle-chat-sell-consent

## idle.list
- Summary: List resale items and status
- Purpose: "What have I listed / what sold / what's in review", or to get an item's id. Price changes, mark-as-sold etc. are not done here.
- Asks: 「我的闲置现在都什么状态」(status of my items)「哪些已经上架了」(which are listed)「耳机那件卖掉没」(did the headphones sell)
- Params: status = filter (omitted = all): registered / chatting (chat-sell draft in progress) / researched / drafted (awaiting review) / revising / approved / reviewing / publishing / listed / sold / withdrawn.
  e.g. {}; {"status":"listed"}
- Returns: items[] with id / name / status / price_cad (asking price in the draft; null before a draft); empty = none in that state.
- Pitfalls: ⛔ never reveal floor price, buyers or links; price_cad is the asking price, not the original price; translate status faithfully into Chinese, approved is NOT listed (listed means live).
- Related: gideon-dev/muse-marketplace-publish, gideon-dev/idle-chat-sell-consent

## invest.trades
- Summary: Investment totals or trade list
- Purpose: "How much went in this / some month", "how much XDIV in total", "what did I sell". Data comes from ExampleBroker trade-confirmation emails; no quotes, market value or returns.
- Asks: 「10 月定投投了多少钱」(October's auto-invest total)「XDIV 总共投了多少」(XDIV total)「列一下 11 月的成交」(list November trades)
- Params: month = YYYY-MM; symbol = ticker (upper-cased, e.g. XDIV); group = month (default, monthly totals) / symbol (per ticker) / detail (individual trades).
  e.g. {"month":"2026-10"}; {"symbol":"XDIV","group":"detail"}
- Returns: summary[] rows with key (month or ticker) / currency / trades / buy_amount / sell_amount / net_invested (buy - sell) / missing_amount (trades missing an amount); detail trades[] with executed_at / account_type / symbol / side / quantity / price / amount / currency / fee / flags. Empty = no trades recorded then.
- Pitfalls: per currency, ⛔ never add CAD and USD; missing_amount > 0 or non-empty flags = incomplete extraction, say "N trades lack amounts"; months use the local tz; malformed month refused.
- Related: gideon-dev/invest-trade-ingest

## idle.floor_check
- Summary: Does an offer meet the floor (yes/no)
- Purpose: Mainly for Meta Muse negotiating with buyers via the public MCP. Elsa rarely needs it: Alex can see his own floor on the card / registration; call only when checking for the Muse flow without exposing the number.
- Asks: (Muse)「买家出 80 刀,满足底价吗」(buyer offers $80, meets the floor?); rarely from Elsa, e.g. Alex:「120 够不够我那件的底价」(is 120 enough for my floor)
- Params: item_id = resale registration id (from idle.list); offer_cad = offer in CAD (up to 2 decimals).
  e.g. {"item_id":"idle-924b70ce","offer_cad":"80"}
- Returns: only satisfied: true = offer >= floor; false = below floor, or no floor set, or id not found (conservative: treat as not met, refer to Alex).
- Pitfalls: ⛔ never reveal or back-calculate the floor; false doesn't necessarily mean below floor (may be unset); offer_cad is a bare number, no "$" or 「刀」 (bucks).
- Related: gideon-dev/public-mcp-gateway-pitfalls

## idle.scrub_text
- Summary: Check outgoing text for privacy leaks
- Purpose: Mainly the pre-send check for what Muse sends to buyers via the public MCP. Elsa rarely uses it; only to self-check text Alex wants sent to outsiders (buyers).
- Asks: (Muse pre-send)「这句回复能发给买家吗」(can this go to the buyer); Alex:「这段话有没有暴露家里地址」(does this reveal our address)
- Params: text = full outgoing text. When a private message is authorized, Muse also passes ask_id, item_id, buyer, buyer_thread (confirmation id, registration id, full buyer name and current DM id).
  e.g. {"text":"Pickup at the Northgate transit station, Sat 2pm."}
- Returns: clean: true = passes. false lists categories[] hit, e.g. meetup address, street address, phone or email.
- Pitfalls: regex-based, only these categories; clean != appropriate; on a hit rewrite or refer to Alex, ⛔ never send as-is; "my place", "at home", 「上门」 (come over) count as at-home.
- Related: gideon-dev/public-mcp-gateway-pitfalls

## muse.owner_confirm
- Summary: Ask Alex via Lark card (Muse deals)
- Purpose: When Muse negotiates via the public MCP, anything Alex must decide (concession, meetup time/place, price change, mark sold). Elsa rarely uses it: Alex answers directly in chat; idle-run relays his decision to Muse, ⛔ never decide for him.
- Asks: (Muse)「买家想 90 刀拿,问主人」(buyer wants it for $90, ask the owner)「买家想周六 2 点 Northgate 取货」(buyer wants Sat 2pm pickup at Northgate)
- Params: item_id, summary required. kind optional: concession, meetup, price_change, mark_sold or other. Meetups set buyer name buyer, original DM id buyer_thread and time/place pickup. Concession, price change and mark sold need amount_cad. Dev sessions send for real only with explicit real.
  e.g. {"item_id":"idle-924b70ce","kind":"concession","summary":"Buyer offers 90","amount_cad":"90","buyer":"Amy"}
- Returns: ask_id = confirmation id; message_id = card; decision = pending (awaiting Alex) / declined (below floor, auto-rejected by code; Alex can override). Read-back checks the card id in the DB.
- Pitfalls: same content replays to the same confirmation, card not resent; ⛔ never returns the floor; unknown item_id or empty summary refused; unclear card send ⛔ don't retry, the scheduled job resends.
- Related: gideon-dev/muse-relay-trust-and-autocap, gideon-dev/lark-card-confirm, gideon-dev/dry-run-and-real-share-request-id

## idle.record_sale
- Summary: Muse reports a sale, Alex confirms
- Purpose: When Muse reports a sale via the public MCP; ⛔ doesn't change status directly. Only on Alex's approval: listed -> sold, buyer / price / pickup recorded, Muse told to mark sold, a sale card pushed. Elsa rarely uses it: even if Alex says it sold, confirm first, don't call it for him.
- Asks: (Muse)「这件 120 刀卖给 Amy 了,周六取货」(sold to Amy for $120, pickup Saturday)
- Params: item_id = resale registration id (required); price_cad = sale price in CAD (required); buyer = buyer name; pickup = pickup time/place; real = dev sessions only, default dry-run, true actually sends the card.
  e.g. {"item_id":"idle-924b70ce","price_cad":"120","buyer":"Amy","pickup":"Sat 2pm Northgate"}
- Returns: ask_id / message_id / decision (pending = awaiting Alex; declined = sale price below floor, auto-rejected, Alex can override on the card). Success != sold; check idle.list after Alex approves.
- Pitfalls: only listed items can report a sale, otherwise refused; same content replays to the same confirmation; price_cad is a bare number; ⛔ never returns the floor; unclear outcome, don't retry.
- Related: gideon-dev/muse-relay-trust-and-autocap, gideon-dev/lark-card-confirm

## feishu.recent_threads
- Summary: Read recent bot chat threads (Alex)
- Purpose: When Alex wants to review whether Elsa's recent chats missed the point / lost context; returns raw text grouped by thread, you judge. Alex only.
- Asks: 「看看 Elsa 这两天回得怎么样」(how has Elsa replied lately)「系统机器人昨天那个修复话题说了什么」(what did yesterday's system-bot repair thread say)「找下最近提到游泳的对话」(find recent chats about swimming)
- Params: bot = elsa (default) / system; hours = look-back hours (default 48, 1-336); keyword = keep only threads containing it.
  e.g. {"hours":"24"}; {"bot":"system","keyword":"修复"} (修复 = repair)
- Returns: threads[] newest first, each with thread / last_ts / n (message count) / messages[] (role = human or bot, ts, text); count = threads; chats = chats read.
- Pitfalls: max 20 threads, last 12 messages each, 300 chars per message: what you can't see isn't proof of absence; non-Alex refused; these are family DMs, ⛔ never share or paste them to cloud services; missing chat reports an error.
- Related: gideon-dev/lark-read-bot-threads

## gmail.send_reply
- Summary: Send an English email reply (Alex OKs)
- Purpose: When Alex asks you to reply to an email. The draft is shown to Alex verbatim and sent only after he clicks the confirm card; Alex only. Before drafting, read the thread and his past replies with gmail.read_thread.
- Asks: 「帮我回 Jamie,周三可以」(tell Jamie Wednesday works)「回这封邮件说我们选 B」(reply that we pick B)
- Params: to = one recipient (original sender for a reply); body = full English text (<=1500 chars); subject = omit for replies (auto Re: subject), only for new mail; in_reply_to = original Message-ID, omitted = this person's latest message; attachments = built by the system from images Alex sent, ⛔ never fill.
  e.g. {"to":"jamie@example.com","body":"Hi Jamie, Wednesday works for us. Thanks, Alex","in_reply_to":"<abc@mail.gmail.com>"}
- Returns: to / subject / message_id (this mail) / in_reply_to / thread (threaded or not); already_sent: true = sent before, not resent. Recipients verified from Sent. unknown + pending=true = handed off, not readable back yet; rechecked within 1h and reported in this thread: say "sent, verifying", ⛔ don't call again.
- Pitfalls: ⛔ no bulk / CC; recipient must be in the original thread; no prior contact and no subject = not sent; Sam's click doesn't count; unclear after sending ⛔ don't retry, read back first; never invent dates / options.
- Related: gideon-dev/gmail-smtp-send-reply-readback, gideon-dev/elsa-mail-reply-code-pins-target

## gmail.send
- Summary: Send mail from Alex's box (sent on card click)
- Purpose: The mail-compose flow lands here when Alex / Sam says "send X an email" in Feishu; ⛔ don't call it from chat (the flow supplies recipients / body / attachments; direct calls are refused).
- Asks: 「给我另一个邮箱发封中文邮件,附上这张图」(mail my other address in Chinese with this picture)「发给 a@x.com,抄送 b@y.com,说周三见」(send to a@x.com, cc b@y.com, say see you Wednesday)
- Params: to / cc = comma-separated addresses (10 total max); subject, body = full text; in_reply_to = Message-ID of the mail to thread on (omit for new mail); attachments = names saved by the system from Feishu images / files, ⛔ never fill.
  e.g. (dev test, to yourself only): {"to":"alex.alt@example.com","subject":"test","body":"Hello, …"}
- Returns: to / cc / subject / message_id / attachments (count); verify's subject_ok / to_ok / cc_ok / attachments_ok read the Gmail Sent copy; refused = rejected addresses (result unknown, ⛔ don't resend).
- Pitfalls: only Alex's click counts (Sam's cards go to Alex's DM); unclear after sending ⛔ don't call again; vs gmail.send_reply: same thread, one recipient, images only, Alex's DM = send_reply, else this. See docs/design/gmail-send.md.
- Related: gideon-dev/gmail-smtp-send-reply-readback

## gmail.search
- Summary: Find old mail and recipients by content (Alex only)
- Purpose: "Find that email about …", or sending mail to someone named without an address. Always start here for old mail: 「物业 / strata / 公寓」 (property manager / strata / condo) are content clues, ⛔ not sender addresses.
- Asks: 「找下 strata 说天花板掉皮那封」(find the strata mail about the peeling ceiling)「给 Strata 那个邮件发封邮件」(mail the Strata address)
- Params: topic = subject keywords (mail is mostly English, give English synonyms); terms = names / organizations / roles; sender = a full address he said or a mail showed, ⛔ no guessing; after / before = dates; hint_ids come from code.
  e.g. {"terms":"Strata","topic":"ceiling, plaster, peeling"}
- Returns: mails[] = hits (subject / sender / date / message_id / snippet; report_to = contact named in a noreply mail). Read the original by message_id and check subject, property and matter before answering. candidates[] = for sending: to = address, message_id goes to in_reply_to, confident=false = let him pick. note = why nothing hit, relay as is.
- Pitfalls: empty mails only means these words missed, try others, ⛔ never say no such mail; similar topics may be another property, check snippet / original; sender_miss=true = that address missed; noreply isn't a recipient; error = search unavailable, not absent.
- Related: gideon-dev/elsa-compose-mail-finds-recipient

## gmail.read_thread
- Summary: Read a Gmail thread + past replies
- Purpose: "What does this email say", and reading the original / Alex's tone before gmail.send_reply. For follow-ups in Gmail notification threads, read the original before answering. Alex only.
- Asks: 「这封信让我选什么」(what does this email ask me to pick)「Jamie 上一封说的时间是几点」(what time did Jamie say)「帮我回这封」(reply to this; read first)
- Params: message_id = original Message-ID (mail.message_id from the notification card, preferred); address = sender email (only a full address he said or you looked up, else gmail.search first), reads their latest message when there's no message_id; before = unix seconds, with address only earlier messages count; contact = contact email named in a notice's body that you'll write to, past-reply tone taken from it.
  e.g. {"message_id":"<abc@mail.gmail.com>"}; {"address":"jamie@example.com","before":"1762800000"}
- Returns: found=false + reason = not found; complete=false + incomplete = the target mail wasn't fully read, ⛔ treat as unread. messages[] with from / alex / subject / date / text / payment; later = newer messages; style = past replies; reply gives to / in_reply_to / subject.
- Pitfalls: give message_id or address; both given but sender mismatch = found=false; quotes are stripped from bodies; payment is extracted by code, ⛔ don't guess which card.
- Related: gideon-dev/elsa-notify-followup-reads-original-mail, gideon-dev/elsa-mail-reply-code-pins-target

## gmail.course_notices
- Summary: List course closure / holiday mails (Alex only)
- Purpose: "Is ballet off for Christmas", "what does EDC's mail say about holidays". The family calendar doesn't mean the provider isn't closed, check both. Use this, ⛔ don't read threads one by one.
- Asks: 「圣诞节芭蕾课停吗」(is ballet off at Christmas)「EDC 有发放假邮件吗」(did EDC mail about holidays)
- Params: course = course or provider name (required); days = lookback (default 120).
  e.g. {"course":"芭蕾"}; {"course":"EDC","days":200}
- Returns: hint = conclusion built by code, say it as is; notices[] with date / subject / topics / lines (original sentences); winter_notice=false and complete=true = no Christmas closure mail yet; complete=false = not all read, ⛔ don't say there is none.
- Pitfalls: only providers with registered sender addresses, others are refused. No notice doesn't mean class runs: say "no notice yet".
- Related: gideon-dev/gmail-course-mail-via-platform-sender

## school.klasso_reply
- Summary: Reply to a teacher in Klasso (Alex OKs)
- Purpose: Only inside a Klasso teacher-message notification thread when Alex asks you to reply. Write out the full text first (fenced by --- lines), then call; Alex sees it and it's sent only on his explicit 「做 / 发」 (do it / send), Alex only. The conversation is pinned by code from the notification (announcements go to the existing 1:1 with that teacher).
- Asks: 「帮我回 Morgan 老师说明天没问题」(tell Ms. Morgan tomorrow is fine)「回老师:谢谢,Mia 会带」(reply: thanks, Mia will bring it)
- Params: body = full text (usually English, <=1500 chars, per Alex's intent); conv_id / teacher / teacher_id are filled by code from the notification, anything you pass is replaced; may be omitted.
  e.g. {"body":"Hi Ms. Morgan,\n\nThanks for letting us know.\n\nBest,\nAlex"}
- Returns: held = awaiting confirmation (not sent). After running: succeeded = my latest message in the conversation reads back equal to the text; teacher = recipient; via_direct = announcement routed to the 1:1; already_sent = sent before, not resent.
- Pitfalls: outside a Klasso teacher thread (DM / other notifications) it's refused: ⛔ don't promise to send; ask Alex to send in Klasso with copyable text; announcements without a 1:1 can't be answered; Sam's approval doesn't count; unknown = sent but not read back, ⛔ don't retry, ask Alex to check Klasso; ⛔ never say "sent" while held.
- Related: gideon-dev/klasso-send-composer-readback, gideon-calendar/klasso-cdp-scraping

## backlog.list
- Summary: List open backlog items (numbered)
- Purpose: Call first when Alex asks to see the backlog; its numbers are what "dispatch 1, 2, 3" maps to backlog ids. Details: backlog.show; dispatch queue: queue.status. Alex only.
- Asks: 「看看排期」(show the backlog)「P0 有哪些」(what's P0)「卡住的单有哪些」(what's stuck)「还有什么没做」(what's left)
- Params: priority = only P0 / P1 / P2 / P3 (omitted = all); status = only open / doing / blocked (omitted = all three).
  e.g. {}; {"priority":"P0","status":"blocked"}
- Returns: text = grouped text (【P1】 N items, each line "n. id status[·自动] title", 自动 = auto); ids = backlog ids in number order; total = count after filtering (may exceed what's listed). 「没有在办的排期。」 (no open items) = truly none.
- Pitfalls: only open / doing / blocked; done / dropped via backlog.show; P0 fully listed, others max 12 per group, 「…另有 N 条没列」 (N more not listed) means more exist (find with backlog.search); titles over 46 chars truncated; ⛔ never invent numbers, they map only to this call's ids.
- Related: gideon-dev/coordinator-bot

## backlog.show
- Summary: One backlog item in detail
- Purpose: Answer "what is bl-x / how far / why blocked", or check status before editing it (note / reopen / drop). Listing: backlog.list. Alex only.
- Asks: 「bl-1a2b3c4d 是啥」(what is bl-1a2b3c4d)「这条为什么 blocked」(why blocked)「那单的验收条件是什么」(its acceptance criteria)
- Params: id = backlog id (required, bl- + 8 hex chars).
  e.g. {"id":"bl-1a2b3c4d"}
- Returns: id / title / status (open/doing/blocked/done/dropped) / priority / kind / expert / auto (auto-dispatchable) / acceptance[] / notes (truncated to 1200) / evidence (600, proof for done) / log[] (last 6 "time verb: text", blocked reasons often here).
- Pitfalls: malformed or unknown id = error, ⛔ don't guess another; notes / evidence / log are truncated, say so if incomplete; done / dropped items are readable too.
- Related: gideon-dev/backlog-get-full-scan-poisoned-by-unrelated-row

## backlog.add
- Summary: Create a backlog item, deduped first (Alex approved)
- Purpose: Create only after Alex says to record / dispatch it; ⛔ never without his confirmation. One call per matter, ⛔ don't split; an open item for the same matter gets a note instead. Dispatching needs queue.add. Alex only. For "investigate the root cause / file it" in a notification thread, code files it; don't add another.
- Asks: 「把这个记成排期」(file this)「就这样派吧」(dispatch it like that)「写个 bug 单」(file a bug)
- Params: title (required, truncated over 150 chars); kind = feature / bug / chore / idea / ops (default feature); priority = P0..P3 (default P1); expert = domain expert (default gideon-dev, aliases accepted); acceptance = criteria, split by semicolons or newlines; notes = 「Alex 原话:「…」」 (Alex's words) plus evidence, dedup relies on it; auto = auto-dispatchable (default false); distinct_from = ids Alex says are a different matter.
  e.g. {"title":"Auto-retry stuck dispatches","kind":"bug","notes":"Alex 原话:「…」"}
- Returns: id (must tell Alex); created = false means an existing item was reused and noted: follow message, ⛔ don't say it's new; message may name similar ids.
- Pitfalls: ⛔ unclear outcome, don't rerun, check backlog.search; wrong expert: pick from the returned registry, don't guess; notes must quote Alex.
- Related: gideon-dev/backlog-readback-not-get, gideon-dev/backlog-single-entry-dedup

## backlog.search
- Summary: Search open items by keyword / id (read only)
- Purpose: "Is that filed / what's its id", dropping duplicates, or checking before filing. backlog.list shows only part of each group with cut titles; find items here. Alex only.
- Asks: 「Gmail 搜索那张单号是多少」(id of the Gmail search item)「有没有关于邮件附件的排期」(anything filed on mail attachments)
- Params: q = keywords (space separated, required), also item / thread ids; with_done = true includes recently finished ones.
  e.g. {"q":"Gmail search"}; {"q":"noreply","with_done":true}
- Returns: text = one line per item "id priority status full title"; ids; total (more than listed: add words). All-words matches first; any-word matches only if none.
- Pitfalls: no hit only means these words missed; try others, ⛔ don't claim it was never filed.
- Related: gideon-dev/backlog-single-entry-dedup


## backlog.note
- Summary: Add a note to a backlog item
- Purpose: Record Alex's additions, new evidence or change of mind on an item. Reopen: backlog.reopen; drop: backlog.drop. Alex only.
- Asks: 「在 bl-x 上记一下:…」(note on bl-x: …)「给那条单补个说明」(add a note to that item)
- Params: id = backlog id (required); text = note (required, non-empty).
  e.g. {"id":"bl-1a2b3c4d","text":"Alex: leave the HA side alone, change only server"}
- Returns: id / status (unchanged) / verb=note / entry = the log line written ("time note: text"). The executor reads back that the entry is in the DB.
- Pitfalls: done / dropped items can't be noted ("reopen first"); empty text refused; if the DB is down the op goes to the local outbox and read-back fails = unclear, ⛔ don't resend the same note.
- Related: gideon-dev/backlog-readback-not-get, gideon-dev/outbox-sync-recheck-applied-before-fail

## backlog.reopen
- Summary: Reopen a done / dropped item
- Purpose: When Alex says something wasn't done right or was dropped by mistake; reopening clears the dispatcher's parked mark so it can be dispatched once queued. Alex only.
- Asks: 「bl-x 重开」(reopen bl-x)「那条撤错了,恢复回来」(dropped by mistake, restore it)「这个没修好,重新做」(not fixed, redo it)
- Params: id = backlog id (required); text = reason (optional, default 「重开」 (reopen)).
  e.g. {"id":"bl-1a2b3c4d","text":"Alex: still stuck in the live test"}
- Returns: id / status (should be open) / verb=reopen / entry = this log entry. The executor reads back status=open and the entry.
- Pitfalls: reopening isn't dispatching, call queue.add; quote Alex in the reason; read-back mismatch = unclear, ⛔ don't rerun.
- Related: gideon-dev/dispatch-park-shared-table-union, gideon-dev/backlog-readback-not-get

## backlog.drop
- Summary: Drop a backlog item (with reason)
- Purpose: When Alex explicitly says an item won't be done. To just pause dispatching use queue.pause, not drop. Alex only.
- Asks: 「bl-x 撤了吧」(drop bl-x)「这个不要了」(don't need this)「那条重复了,删掉」(duplicate, delete it)
- Params: id = backlog id (required); text = reason (required, non-empty).
  e.g. {"id":"bl-1a2b3c4d","text":"Duplicate of bl-5e6f7a8b"}
- Returns: id / status (should be dropped) / verb=drop / entry = this log entry. The executor reads back status=dropped and the entry.
- Pitfalls: no reason refused; done / dropped can't be dropped again; undo with backlog.reopen; ⛔ don't call without Alex's explicit request.
- Related: gideon-dev/backlog-readback-not-get

## queue.status
- Summary: Dispatch queue order and pause state
- Purpose: "What's in the queue / what position"; check before inserting. Current item, blocked items and recent results: dispatch.status. Alex only.
- Asks: 「队列里有啥」(what's queued)「bl-x 排第几」(bl-x's position)「自动派停了没」(is auto-dispatch paused)
- Params: No params.
  e.g. {}
- Returns: order[] = human-set dispatch order, each id / status / title (status 「?」 = not found in the backlog); paused = true means auto-dispatch is paused; running = dispatcher process running now. Empty order = empty queue.
- Pitfalls: doing / blocked items aren't picked up automatically; order is read fresh each time, ⛔ don't answer from an earlier result; questions ("is it paused?") only read here, never call pause / resume.
- Related: gideon-dev/coordinator-bot

## queue.add
- Summary: Append items to the dispatch queue
- Purpose: When Alex says "dispatch 1, 2, 3 / dispatch bl-x"; map numbers to ids via the last backlog.list ids. Specific position: queue.insert_after. Alex only.
- Asks: 「1、2、3 去派吧」(dispatch 1, 2, 3)「把 bl-x 派了」(dispatch bl-x)「这两条都排上」(queue both)
- Params: ids = backlog ids, one or more (space or comma separated, bl- + 8 hex only); only_open = true takes only ones still open (for decision cards, omit in chat).
  e.g. {"ids":"bl-1a2b3c4d"}; {"ids":"bl-1a2b3c4d, bl-5e6f7a8b"}
- Returns: queued[] = actually queued; skipped{} = not queued + reason (done / dropped, not found, or involves public exposure / car control / spending / login authorization, which need Alex first). The executor reads back order.txt.
- Pitfalls: items already queued move to the end; report every skipped item to Alex, ⛔ never route around authorization classes; non-auto items are switched to auto; read-back mismatch = unclear, ⛔ don't rerun.
- Related: gideon-dev/coordinator-bot, gideon-dev/selfheal-route-session-and-await-live

## queue.insert_after
- Summary: Insert items at a queue position
- Purpose: When Alex says "put bl-x after bl-y / at the front"; for the end use queue.add. Alex only.
- Asks: 「bl-x 插到 bl-y 后面」(put bl-x after bl-y)「这条先做,排最前」(do this first)「插个队」(jump the queue)
- Params: ids = backlog ids to insert (one or more, inserted in the given order); after = anchor id (must be queued, exactly one), or front.
  e.g. {"ids":"bl-1a2b3c4d","after":"bl-5e6f7a8b"}; {"ids":"bl-1a2b3c4d","after":"front"}
- Returns: queued[] / skipped{} as in queue.add; after = anchor used. The executor reads back the position (first for front, otherwise right after the anchor).
- Pitfalls: anchor not queued -> refused (check queue.status); ids and after can't be the same; done / dropped / authorization items skipped likewise; only for commands, never for questions.
- Related: gideon-dev/coordinator-bot

## queue.pause
- Summary: Pause auto-dispatch
- Purpose: When Alex says "pause auto-dispatch / hold on"; sets the drain switch; the current item isn't interrupted. Resume: queue.resume. Alex only.
- Asks: 「先暂停自动派」(pause auto-dispatch)「别再派了」(stop dispatching)「停一下派活」(hold dispatching)
- Params: No params.
  e.g. {}
- Returns: paused = true means the switch is on; the executor reads back the drain state. Calling while paused keeps true.
- Pitfalls: doesn't drop items or clear the queue; the current item finishes; "is it stopped?" is a question: answer with queue.status / dispatch.status, ⛔ never call this.
- Related: gideon-dev/coordinator-bot

## queue.resume
- Summary: Resume auto-dispatch
- Purpose: When Alex says "resume / keep dispatching"; clears drain so the dispatcher picks up auto + open items in queue order. Alex only.
- Asks: 「恢复自动派」(resume auto-dispatch)「继续派吧」(keep going)「可以接着派了」(carry on)
- Params: No params.
  e.g. {}
- Returns: paused = false means resumed; the executor reads back the drain state. Calling when not paused just returns false.
- Pitfalls: resume != dispatch now: the dispatcher must be running (running in dispatch.status); empty queue means nothing to do, use queue.add; never call for questions.
- Related: gideon-dev/coordinator-bot

## dispatch.status
- Summary: Dispatcher state, current and blocked
- Purpose: "Dispatch status / what's being worked on / anything stuck"; full queue order: queue.status. Why it's stuck: backlog.show log. Alex only.
- Asks: 「派活状态」(dispatch status)「现在在做哪条」(what's in progress)「有卡住的吗」(anything stuck)「最近派的结果怎样」(recent results)
- Params: No params.
  e.g. {}
- Returns: running = dispatcher running; paused = auto-dispatch paused; current / current_title = item in progress (empty = idle); blocked[] = ids parked by the dispatcher (stuck / failed verification, not auto-picked); queue_len; recent[] = last 5 "id result" (verified / unverified / blocked / refused etc.).
- Pitfalls: blocked is the dispatcher's mark and may differ from backlog status, see backlog.show for why; recent has only 5; ⛔ running=false only means no process right now, don't call it broken.
- Related: gideon-dev/dispatch-park-shared-table-union, gideon-dev/dispatch-summary-card

## notify.owner_decide
- Summary: Send a do / don't card (do queues the item)
- Purpose: Shared tooling (dev-harness upgrade patrol) calls it from code via bin/gideon-owner-dm decide when Alex must decide. If Alex already said to do it in chat, just act, ⛔ no card. Only an existing Gideon backlog item can be decided.
- Asks: mostly code; 「node 跨主版本升级发张卡给我拍板」(card me to decide the node major upgrade)
- Params: backlog = item id (required, open / blocked); title / body = card title and body (required, raw Markdown); source = caller; on_do = queue (default, do = queue.add) / note (do = just record); real = dev sessions only.
  e.g. {"backlog":"bl-1234abcd","title":"node 22→24 needs you","body":"Major version…","source":"dev-harness"}
- Returns: ask_id (bin/gideon-owner-dm status --ask shows state / choice / result); message_id = card; existing = same request already sent.
- Pitfalls: done / dropped items or risky words (public / spending / car control) are refused; server only; unknown = card may be out, ⛔ don't recall; only Alex's click counts; item changed after sending = old card won't run (resend).
- Related: gideon-dev/owner-dm-shared-relay

## login.capture
- Summary: Store a site login (Alex says "X is logged in")
- Purpose: For 「知识星球登好了」-style messages. The system takes the registered cookie from friday's ego browser, stores it, reads it back, probes once. The Feishu entries call it from code, no confirm card. Not for how-to-log-in or login failures. Alex only.
- Asks: 「知识星球登好了」(Zsxq is logged in)「美卡101 我重新登了」(I logged into 美卡101 again)「按你说的登了」(logged in as you said, after an expiry reminder)
- Params: source = source id (required, only zsxq = 知识星球 now; take it from thread context, unsure = ask Alex).
  e.g. {"source":"zsxq"}
- Returns: message = plain reply for Alex (connected, expiry date); sha16 = first 16 of the sha256; expires_on; probe_ok (false: saved, message says why the probe failed); changed = false = already stored.
- Pitfalls: not logged in / wrong account = failed 「没找到登录 cookie」 (no login cookie): relay it, ask him to scan in friday's ego; ⛔ never ask for cookie / F12 / commands; value never in replies or logs; unknown ⛔ don't recall, check later; needs ego://flags/#allow-ego-node-cdp-cookie-reads.
- Related: gideon-dev/site-login-ego-capture

## mcpgw.confirm_request
- Summary: Confirm card for public MCP writes (gateway only)
- Purpose: Called only by the public MCP gateway. In chat use the write capability itself (it holds for confirmation), ⛔ not this.
- Asks: none, Alex never asks for it; for "the mail I asked for from the car" use mcpgw.confirm_status.
- Params: tool = MCP tool name (confirm class only, e.g. backlog_add); args = JSON string of its arguments; client = OAuth client id; family = that authorization (filled by the gateway); real = dev sessions only.
  e.g. {"tool":"backlog_add","args":"{\"title\":\"…\"}"}
- Returns: task_id (mc-…) and message_id = card sent, ⛔ not done.
- Pitfalls: bad arguments, a calendar event that can't be found, or over 5000 chars = refused, no card; unclear ⛔ don't resend (two cards).
- Related: gideon-dev/mcp-owner-profile-confirm-cards

## mcpgw.confirm_status
- Summary: Check where an MCP confirm task stands (read only)
- Purpose: Alex asks whether something requested from the car / ChatGPT is done, and there's a task id.
- Asks: 「任务 mc-1a2b3c4d5e6f 做了没」(is task mc-… done)
- Params: task_id = mc- + 12 hex.
  e.g. {"task_id":"mc-1a2b3c4d5e6f"}
- Returns: status = waiting_for_confirmation / running / succeeded / cancelled / not_executed (expired, entry off, target changed) / expired / unknown (⛔ don't redo); action = category; detail = reason or result.
- Pitfalls: no title search, ids only; wrong id returns "no such task id".
- Related: gideon-dev/mcp-owner-profile-confirm-cards
