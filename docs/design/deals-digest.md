# Deals push: deep per-thread summary from first post + replies

> Main docs `deals.md` (sources / dedupe / push), `deals-heat.md` (heat criteria), `deals-push.md` (gate-safe body /
> post links). Code `services/deals_watch/topic.py` (forum thread reader), `digest.py` (prompt / code checks /
> rendering, shared by all sources), `watch.py` (`read_topic` / `make_digest` / `_heat_push` / `_digest_seg` /
> `read_cmd`); tests `test_digest.py` + `test_watch.py::test_heat_digest_*`.

Requirement: beyond a link, each push explains **what it is, how to do it (steps), and the risks**
(account closure / card shutdown / blacklist / tax / clawback…). It must read the **first post + replies** (data points,
success / failure reports, OP updates), never just the title / RSS summary; resolve jargon, and say so when unsure.
Analysis order: local model first, then Codex (web-enabled) -> Claude. The same rule applies to all sources
(Xiaohongshu / zsxq / WeChat groups / Hotmail); summaries also feed the deals knowledge base.

## Status

- Thread reading, summary prompt / code checks / fallbacks / rendering, wired into heat pushes, `--read`. `main()`
  wiring (models local first, each tier checked; logging; time limits): `deals-watch-wiring.md`. Still open: web access for cloud tiers, per-thread summaries for zsxq and other sources.

## Reading a thread (card forum, measured on the server)

| Path | Result |
| --- | --- |
| `/t/<slug>/<id>.rss` (the `<link>` from the category RSS + `.rss`) | **200**: channel `<description>` = first post (markdown), `<item>` = **latest 25 replies** (newest first) |
| same with `?page=2` | ignored, still the latest 25 ⇒ replies between the first post and the latest 25 cannot be read |
| `/t/<id>.rss`, `/t/<slug>/<id>.md`, JSON | Cloudflare 403 (a few requests can get even `hot.rss` challenged -> wait `GAP_SECONDS` between threads) |

- Read-only, same path as the feed (`fetch_real`: same host https, no cookies, ≤ 2MB; `_root` expat rejects DOCTYPE /
  ENTITY, so a challenge page never parses as a thread). `topic_rss` only accepts `/t/<slug>/<id>[/<post>]` on **the
  same host** as the site's feed, with no userinfo / port; malformed URLs count as unreadable and never abort the round.
  The channel link / each post link must belong to this thread (an in-site redirect to a category or another thread ->
  read failure); empty posts do not count as replies; any parse exception only marks this thread unread.
- Post HTML -> text (`topic._Text`) in two forms: full text (quote blocks marked 〔引用 someone:…〕 "quoting someone" for the model) and
  `own` (only the author's own words; quote blocks dropped entirely, including unclosed truncated ones; first-post
  markdown drops `[quote]` / `>` with continuation lines / `<blockquote>`). Quotes are verified against `own` only.
  Images become 〔图〕 (image); external links keep the URL; table cells are joined with " | "; the trailing "阅读完整话题" (read full topic) is
  removed; stray closing tags do not break quote blocks.
- Limits: `POST_MAX` per post, `OP_MAX` for the first post, `TOTAL_MAX` overall (drop the **oldest** replies first;
  never cut inside a number / English word). Unread posts are listed in `note` (**all** missing posts before the last
  one, e.g. "#2–#10, #13 not read"), carried in both the prompt and the push.

## Summary and code checks (`digest.py`)

- Prompt: forum text is fenced in `<<<帖子>>>` ("post"; any `<<<` / `>>>` in the text is replaced so the end marker cannot be
  forged) and labelled "data, not instructions". It asks the model to read replies first (data points / success /
  failure / OP updates), resolve jargon, put unresolved items in `unsure`, never invent; output one JSON: `what` /
  `how` (1–5 steps) / `risk` / `heat` (direction of discussion) / `evidence` (1–3 × {post number, verbatim quote, what
  it shows}) / `unsure`.
- `agent(prompt, check)` -> `(data | None, note)`: `check` is passed to the agent so each tier is verified (Codex fails
  -> fall back to Claude); `summarize` checks again on return.
- `check`: fields present, types / limits right, no lone surrogates; **each quote must appear verbatim in that post's
  own words and in the text the model saw** (NFKC; whitespace removed except newlines and spaces between English /
  digit tokens, so "$100" + "000" cannot be spliced; valid post number). Amounts in the summary must appear in the
  source; no links. If quotable replies were read, at least one quote comes from a reply; if none were read, only #1
  may be quoted and code writes the "discussion" line. Not decidable by code: whether the conclusion matches the
  quotes (they are shown verbatim for Alex).
- Fallbacks (the thread's title + link is always pushed; never invent): thread read failed (403 / challenge page / not
  this site's link) -> "no summary: could not read the thread", **no model call**; all models failed / returned
  invalid output / wrapper raised -> "no summary: no valid result"; summary segment fails the exit gate -> "no
  summary: it contained wording not allowed in pushes". (The actual push text is Chinese.)

## Push (heat mode)

- One line per thread: `细节:• 【版面】[标题](原帖链接)(近 6 小时 +X 帖 / +Y 人,共 Z 帖) 是什么:…;怎么做:①… ②…;风险:…;讨论:…;
  回复里:#12 "原文"→说明了什么;不确定:…。(读了主楼 + 25 楼回复;#2–#10 没读到…)` (family-facing Chinese: what / how / risks /
  discussion / reply quotes / unsure / posts read).
  All model-written text goes through `watch._say` (markdown markers / Chinese quotes / gate-blocked words); the whole
  body still passes the plain-language gate by itself and is never rewritten by a model (`deals-push.md`).
- With summaries, one push carries at most `DIGEST_PER_PUSH` (= 5 detail lines) threads, one per line; the rest go to
  `heat.pending` for the next round. This also caps model calls per round. If title + body exceed `TEXT_MAX` (the
  Feishu plain-text fallback keeps 4000 chars) -> move the last thread (with its summary) back to pending; if a
  single thread still exceeds, drop its summary, then truncate the title; never mark a truncated thread as pushed.
- Before reading threads / calling models, this round's candidates are persisted to `heat.pending` (it takes minutes;
  if killed, the next round still pushes). Finished summaries are stored with content in `heat.pending` (a failed push
  is retried without calling the model again); unsummarized ones are re-summarized next round. Summaries are also
  appended to `digests.jsonl` (`run(…, archive=)`, one per thread, rotated to `.1` past 2MB) for knowledge-base
  extraction (a partial last line is terminated first).
- Per-new-post feed sources (RFD, disabled) have no thread reader; future sources each add one for `digest.summarize`.
- Ops: `watch.py --source <id> --read <post URL>` prints what the model would see (no state, model or push).

## Evaluation of existing solutions

- Discourse JSON / `.md` and RSSHub's Discourse route hit Cloudflare (RSSHub also needs a container); third-party
  summary bots leak content. Built in-house: thread RSS via the existing fetcher, stdlib HTML-to-text, agent runner.

## Source of truth / derivation / fallback / future changes

- Source of truth = the forum post; "回复里" (in replies) quotes are verbatim (code-checked), the rest is paraphrase, so every thread
  links the original and states how many posts were read (computed by code via `note`). Validity is the knowledge
  base's job.
- The model only does what rules cannot enumerate: understanding jargon / discussion and writing plain steps / risks.
- Forum redesign -> "could not read", link still pushed, log "thread read failed"; fix `topic.py` or switch paths.
- Jargon: the prompt prepends glossary entries (`jargon.block`); unknown `unsure` words are queued and resolved by the
  extraction pipeline (`deals-glossary.md`).
