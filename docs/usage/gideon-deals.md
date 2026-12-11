# gideon-deals capability usage cards

> Read at runtime by Elsa / the system bot (injected by code on demand). Format and length are validated by `src/gideon/usagecards.py`; see `docs/design/usage-cards.md`.

## deals.search
- Summary: Deals KB: offers and methods
- Purpose: The ONLY source for offers / sign-up bonuses / carrier promos / cashback / techniques (gift cards, MS, retention); ⛔ never from memory or web.search. Call without node first (catalog routes) -> node to switch -> offer / method for how-to.
- Asks: 「Rogers 有什么 iPhone offer」(which offers)「O12 怎么申请」(how to apply)「Canadian Tire 礼品卡怎么刷」(method)「walmart.ca 现在哪个返利网最高」(best portal)「我最近要买 iPhone 17 Pro Max」(buying soon)
- Params: node = catalog node / category id; query = question; offer = O-number; method = M-number.
  e.g. {"query":"Rogers iPhone"}; {"node":"card-bonus/amex"}; {"offer":"O12"}; {"method":"M3"}
- Returns: answer = code-built reply (copy verbatim); offers[] active (with end date; unverified -> no end date, seen on date X), inactive[] expired / maybe dead; lib=methods: methods[] usable (cite date, flag risky), methods_inactive[] dead; routed=none carries the catalog; live = background live search (DMs Alex); sources = source list; qtype=portal = cashback comparison; qtype=buy = cheapest buy path (copy answer; asks for missing info).
- Pitfalls: output gate: one line per item with 〔O编号〕/〔M编号〕; active offers need an end date and the source link on the last line 「细节:〔O12〕链接」(details: link); dead ones stated as dead, ⛔ recommended; items / links / amounts not in the KB rejected; not in KB -> say so + copy live-search status; name every source, unconnected ones after 「没查:」(not checked).
- Related: gideon-dev/deals-kb-offer-gate, gideon-deals/deals-portal-compare, gideon-deals/deals-methods-feedback-status

## deals.track
- Summary: Watch the cheapest buy path
- Purpose: When Alex says "watch the cheapest path for X daily / weekly". Each run re-checks sources; the first result is always pushed, later ones only when cheaper or a new method appears. Reads sources only; ⛔ never orders for him.
- Asks: 「每天帮我盯 iPhone 17 Pro Max 的最便宜路径」(watch the cheapest path daily)「每周看一下这个价」(check weekly; in the buy-request DM thread)
- Params: item = product name; country = CA / US / CN; spec (capacity for iPhones); budget, channels may be empty (= any); every = daily / weekly; until = YYYY-MM-DD (empty = until bought / cancelled). Fill from the 「追踪用:」 (for tracking) last line of that DM.
  e.g. {"item":"iPhone 17 Pro Max","country":"CA","spec":"256GB","every":"daily"}
- Returns: answer = assembled reply (copy verbatim); id / ids = watch number T<n>; created=false = already watched, only the frequency changed.
- Pitfalls: missing country / spec fails (ask him first); the reply must mention the T number; unknown -> say it's unconfirmed, ⛔ don't call again.
- Related: gideon-deals/deals-buy-cheapest-path

## deals.untrack
- Summary: Cancel a cheapest-path watch
- Purpose: When Alex says "cancel the iPhone watch / cancel T3", or replies cancel / stop / bought under a watch push; in a push thread prefer the number shown as 「追踪〔T3〕」 (tracking T3).
- Asks: 「取消」(cancel, in the push thread)「取消 iPhone 那个追踪」(cancel the iPhone watch)「T3 不用盯了」(stop watching T3)
- Params: id = watch number (T3, preferred); item = product name when there's no number. e.g. {"id":"T3"}; {"item":"iPhone"}
- Returns: answer = assembled reply (copy verbatim); ids = cancelled numbers; success only when read-back confirms it is void.
- Pitfalls: a name matching several watches fails and lists the numbers -> ask which one; ⛔ never say "cancelled" without a successful call (the output gate checks).
- Related: gideon-deals/deals-buy-cheapest-path

## deals.tracks
- Summary: List active cheapest-path watches
- Purpose: When Alex asks what he is watching; lists active watches plus those cancelled / expired within 7 days.
- Asks: 「我在盯哪些」(what am I watching)「现在有哪些追踪」(current watches)
- Params: No params. e.g. {}
- Returns: answer = assembled reply (copy verbatim); subs[] each has id, label, every, until, status, last (last pushed net price); ids = active numbers.
- Pitfalls: mention every active number; if none, say so.
- Related: gideon-deals/deals-buy-cheapest-path
