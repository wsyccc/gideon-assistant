# Deals: push only heating-up threads from the card forum

> Main doc `docs/design/deals.md` (sources, dedupe, push, alerts); code `services/deals_watch/watch.py::run_heat`,
> thresholds in `config/deals.toml [source.heat]`.

Design decision: plain new-post pushes were not useful. For the card forum only the "玩卡" (card play) category is watched, and new
posts are not pushed; only threads with many recent replies (heating up) are. Other sources such as RFD are not
pushed; unpushed threads are ingested silently into the deals knowledge base.

- **Where reply counts come from**: each Discourse RSS `description` = first post + `<p><small>N 个帖子 - M 位参与者</small></p>`
  (English UI: `posts - participants`; count includes the first post) + `<p><a href="<thread link>">阅读完整话题</a></p>` ("read full topic");
  `parse_feed` extracts `posts` / `participants`. Pinned threads (`discourse:topicPinned = Yes`) are ignored.
  The same wording can appear in the body (pasted stats), so only a `<small>` that alone fills its `<p>`, is entirely
  the stats, and is immediately followed by exactly the link whose href = this thread's `<link>` (anchored at the end)
  is accepted, matched on raw HTML. Anything else = unparsable -> failure alert; never fall back to body numbers
  (that would push wrongly and suppress the alert). Tags are matched with `[^<>]*` (no quadratic backtracking).
  Readable: category RSS, site-wide `hot.rss` / `top.rss?period=daily` / `latest.rss`; category-level `/l/top.rss`,
  `/l/hot.rss`, `/l/latest.rss` and JSON are Cloudflare 403.
- **Why also site-wide hot / top**: the category RSS is ordered by post time with only ~25 threads (≈ one day), so older
  threads roll out however hot they are; threads in `categories` (玩卡 / 信用卡 / 银行账户 = card play / credit cards /
  bank accounts) from site-wide hot / top fill the gap. Failing extra feeds are only logged, not counted as a site failure.
- **Heat test** (`run_heat` / `heat_delta`, thresholds `[source.heat]`): each round records a (time, posts,
  participants) snapshot for every thread seen (2 windows kept); new posts in the last `window_hours` ≥
  `min_new_posts` **or** new participants ≥ `min_new_participants` = heating up. Baseline = the estimated value at the
  window start: linear interpolation between the last snapshot before and the first snapshot after the start (using
  the pre-window snapshot directly would count growth outside the window when a thread rolls out of the feed and
  back). With no pre-window snapshot, threads posted inside the window start from (post time, 1 post, 1 person);
  otherwise (old thread seen for the first time / after a gap) use the earliest in-window snapshot (only observed
  in-window growth, conservative; cumulative counts are never treated as growth). Heat mode only supports
  `match = "all"` (watch words only add ⭐ and sort first).
- **Once per thread**: pushed threads (succeeded / unknown) are recorded in `heat.heated` (capped at `HEATED_CAP`) and
  never pushed again even if they heat up again.
- **Pending `heat.pending`**: threads whose push failed or that did not fit (over `MAX_PER_PUSH`; the push ends with
  "N more threads next round") are stored with content (title / link / category / post count / delta, time and window
  at judgement) in `heat.pending`, with per-thread `tries` (not fitting does not count). Next round they are re-pushed
  with a new request_id **regardless of whether they are still hot, still in the feed, or the forum is reachable**
  (otherwise threads that rolled out of the feed or cooled down would be lost). After `MAX_TRIES`
  failures, give up (marked pushed).
  - Re-check before push (`_heat_recheck`, on stored content): dropped if pinned in any feed this round (category /
    hot / top), or no copy's category is in `categories`, or it matches the current `exclude` (if present in this
    round's feeds check every copy, any category; otherwise check the stored title), or it rolled out of the feed and
    its stored category is no longer in `categories`. Missing reply counts this round alone do not drop it. Failed
    counts of dropped threads go to `heat.tries` (capped at `TRIES_CAP`, not expired with snapshots) and continue if
    the thread heats up again. New heating threads follow the same rule: pinned in any copy -> ignored; any copy's
    title matches `exclude` -> not pushed.
  - Still in this round's feed -> title / category from the first copy (category feed first), post count from a copy
    that has one; if still hot, use this round's delta. If not re-judged hot, write "MM-DD HH:MM 判升温时近 N 小时 +X 帖"
    ("when judged hot at MM-DD HH:MM: +X posts in N h") rather than presenting the old delta as "last N hours"; all
    re-pushes -> title "补推 N 帖之前升温的" (re-pushing N earlier hot threads), mixed -> "N 帖正在升温(含补推 M 帖)"
    (N heating up, incl. M re-pushes).
  - Capped at `PENDING_CAP`. Threads moved out by body shortening go to the head of the queue, and the reported pending
    count is the actual retained number. Failed threads with tries left are appended to the tail in order. When
    recovering a failed receipt, re-check first, then cap. Trimmed tail entries are recorded in `heat.heated`; the log
    lists the count and the first few titles.
  - Selection is first-come-first-served: pending threads in stored order first, then new heating threads (watch-word
    hits first, then by new post count). Watch words do not drive selection (else ⭐ threads could starve pending ones);
    display still puts ⭐ first. A failing main feed still counts a try;
    re-check against readable extra feeds and re-push. XML decode failure counts as `format`.
  - `heat.inflight` stores the batch threads, tries, summaries and request ID. While summarizing it is marked
    `preparing`; an interruption recovers as not submitted. The mark is cleared and persisted before pushing. A send
    interruption recovers per the receipt rules in `deals.md`. Legacy `heat.tries` (counts only) is still read.
- **First switch to heat mode** only records snapshots without pushing (avoids a burst of old threads); old per-new-post `seen` / `pending` are cleared.
- **Redesign signal**: no thread in the category feed has a post count and a category in `categories` (reply-count
  format or category name changed) -> counted as a `format` failure; alert after `ALERT_AFTER` consecutive rounds.
- Push: `撸毛 · 美卡论坛 · 玩卡:N 帖正在升温` (deals · US card forum · card play: N threads heating up), three-part body + "细节:• 【版面】[标题](原帖链接)(近 6 小时 +X 帖 / +Y 人,共 Z 帖)"
  lines (family-facing Chinese); it passes the plain-language gate by itself and is not rewritten by a model
  (`deals-push.md`). At most `MAX_PER_PUSH` threads per push (two per line when more than the detail-line slots). With
  per-thread deep summaries (`deals-digest.md`) it is one thread per line, at most `DIGEST_PER_PUSH`, and summaries
  are stored with content in `heat.pending`.
- `--peek` on heat sources lists posts / participants per thread (heat needs two snapshots, so it is not judged).
- Newly judged heating threads are dropped into the deals knowledge-base inbox (`run_heat(inbox=)` -> `_kb_inbox`, real
  rounds only; delivery failure is only logged and never blocks the push); the extraction pipeline reads the thread
  and silently ingests offers (`deals-extract.md`).

## Evaluation / source of truth

- Discourse JSON and category-level RSS are Cloudflare 403; third-party watchers add dependencies. Decision: build
  snapshot-diff heat detection on the existing read-only fetcher; no dependency, no login, no model.
- Source of truth = post / participant counts in the forum RSS; heat is derived from snapshot differences. A format
  change makes the category feed unjudgeable -> redesign alert; thresholds are tuned in config from owner feedback.
