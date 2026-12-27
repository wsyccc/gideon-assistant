# Deals: model judgement of each new Hotmail mail, push only what is worthwhile

> Mailbox reading `deals-hotmail.md`; push / dedupe `deals.md`; model wiring `deals-watch-wiring.md`; knowledge-base
> extraction `deals-extract.md`. Code `services/deals_watch/mailjudge.py` (prompt / cleaning / code checks / push
> line), `watch.py` (`run_mail_judge`, `render_mail`, `--judge` / `--requeue`), `hotmail.py` (`store_mark`); tests
> `test_mailjudge.py`.

## Why

The mailbox is nearly all marketing: forwarding everything is noise, and storing only gives no visible value. Design decision: each new mail is read by a model via the runner (local first) to decide whether it is
an offer worth acting on, and to write what / how / deadline / risk. Only worthwhile mails are pushed via Elsa; the rest
go silently into the knowledge base. Mail is never forwarded as-is.

## How it runs (cron every 30 minutes, source registered with `judge = true`)

1. The inbox is read read-only as before, deduped by Message-ID, new mails stored locally (mode 0600); new mail ids
   chosen by `select` go into the judge queue `st["jq"]` (newest first, ≤ `JQ_CAP`). `skip_senders` (e.g. work
   notifications from github.com / acme.io) are stored but not judged. With `judge = true`, `run_source` never
   forwards new mails as-is.
2. `run_mail_judge` (right after this source in `run()`, whether or not the inbox read succeeded): load the body from
   the store -> `mailjudge.judge` -> write the result back to the stored mail (`hotmail.store_mark`: `judge` /
   `judge_tries` / `pushed`, verified by read-back); **dequeue only after the write succeeds**; persist once per mail.
   - At most `JUDGE_PER_ROUND` mails per round; stop when `agent.left()` (time left this round, shared with heat
     summaries under `DIGEST_ROUND_S`) is below `JUDGE_MIN_LEFT_S`; the rest wait for the next round without counting
     a try.
   - Not judged -> `judge_tries` +1, retry next round; give up after `JUDGE_TRIES`. No body / account-security mail
     (`sensitive`) -> never sent to a model.
   - Result cannot be written to the store -> the mail stays queued, no more judging this round, rc 1. A queued mail
     already judged (killed between store write and state save) -> its stored result goes to the push / delivery
     queues.
3. Worthwhile (`worth`; the deadline is rechecked by code and must not have passed; an explicit year is respected) and
   `notify = true` -> push queue `jpush`; offers -> delivery queue `jkb` (rechecked against the stored mail before
   delivery). Unjudged / non-offer mails are never delivered (unconfirmed mail never reaches the NAS or cloud
   extraction).
4. Delivery to the knowledge-base inbox (`raw.inbox_put` with `mail` content, 0600): body = `kb_text` (cleaned, masked,
   **links replaced with 〔链接〕 (link)** so enrichment never clicks unsubscribe / tracking links); provenance is always
   `email:<source id>:<Message-ID digest>` (never the web-version link, which carries recipient parameters). Failed
   deliveries stay for the next round (≤ `JKB_CAP`). `ingest.py` reads `[extract] mail_sources` and stores directly
   into `deals_raw` (kind = email, key = Message-ID, no re-read); materials via `extract.mail_materials`.
5. At most `MAIL_PER_PUSH` mails per batch and `MAIL_PUSH_DAY_MAX` per day; overflow is recorded as
   `skipped-day-cap`. Expired ones are recorded as `expired`. Before pushing, mail IDs, tries and the request ID are
   saved to `jinflight`; body and judgement are read from the private store. Receipts are checked per `deals.md`.
   Re-pushes go first, with a new ID, `force`, and a fresh deadline check. Counted against the push's start day
   (recovered delivered / ambiguous pushes: the recovery day). If the body exceeds `TEXT_MAX`, move
   the last mail to the next round; with only one left, omit quotes and unsure items.

The three-part push body passes the plain-language gate by itself (family-facing Chinese): "结论:撸毛 · Hotmail 邮箱:N
封值得看的优惠", "发生了什么", "要你做什么:想撸就照下面的步骤在截止前办;不想要不用管", one line per mail
`• 【发件人】[主题](网页版)(发信时刻) 是什么;怎么做 ①②;截止;要注意;为什么推;信里:"原话"→说明;不确定`
(conclusion: N offers worth a look / what happened / what to do: act before the deadline or ignore; per mail: what,
how, deadline, caveats, why pushed, quote, unsure).

## Model and code checks (`mailjudge.py`)

- Uses `watch.make_agent` (same call site as `deals-digest`, local-first `runner.CHAIN`, tools=none), `keys =
  MODEL_KEYS`, at most `POST_S` per mail.
- Source text `mail_text`: subject / sender / send time / body; body via `hotmail.compact` (entities decoded,
  zero-width and leftover entities removed, links replaced with 〔链接〕; the store also cleans before truncating: one
  retailer mail led with 1500 chars of `&#847;`) + `scrub` (emails, ≥6-digit numbers, last-4 digits,
  verification codes; numbers with points / miles units are kept), truncated to `TEXT_MAX`. Fenced in `<<<邮件>>>` (mail);
  the prompt includes today's date. Subjects that look like verification codes / passwords / receipts / bills, or
  bodies that start like a verification-code mail, are never sent to a model.
- Output: `kind` (offer / ad / other), `worth` (true only for offers; false when unsure), `why`, `what`, `how` 1–4
  steps, `deadline` (verbatim, or "信里没写" = not stated in the mail), `risk`, `evidence` 1–3 verbatim quotes, `unsure`.
- `check`: keys present, types / lengths / counts; kind one of three; worth is boolean and only for offers; quotes
  verbatim in the source; deadline verbatim or "信里没写"; amounts with units / percentages (`gate.money`), multipliers
  and "k" forms must appear in the source (per field); no links. Rejected -> reason appended to the prompt, same tier
  retries once, then the next tier.
- Whether it is worthwhile, and whether a number is a threshold or a reward, cannot be decided by code, so the model
  decides; the push shows the reasoning and quotes for the owner to judge; `unsure` items go to the jargon queue.
- Local model measured 88–182 s per mail; both samples passed checks ("offer, not worthwhile").

## Ops

- `watch.py --source <id> --judge <Message-ID or index>`: judge this stored mail now and print the result and the push
  body it would produce; no writes, no push.
- `--requeue <same>` (under watch.lock): put it at the front of the queue and persist, then clear its old result; the
  next real round judges it (for acceptance testing).
- Dev-session dry-runs do not judge (`mailbox=None`; judging writes the real store). Too noisy -> `notify = false`
  (still judged and delivered to the knowledge base, nothing pushed).

## Evaluation of existing solutions

- Outlook Focused Inbox only splits important / other and cannot judge reward thresholds; paid digest services
  (SaneBox etc.) need the whole mailbox (rejected). Decision: build it on deals-watch with the runner (local model
  first, masked copy to cloud tiers); judging + code checks are ~100 lines.

## Source of truth / derivation / fallback

Source of truth = the original mail; the judgement is a paraphrase with verbatim quotes. Deadlines are quoted, never
converted (expiry comes from `kb.derive`); the daily cap uses the family time-zone date; local-model speed is handled
via `agent.left()`. The model only decides "concrete offer? worth interrupting? how to get it"; all tiers fail -> retry
next round, give up after 3 -> not pushed, handed to the knowledge-base extraction pipeline (Codex → agy → Claude).

## What may change / failure handling

- Too lenient: daily cap; tighten worth criteria in `mailjudge.PROMPT`, or `notify = false`.
- Too strict: `--judge` a few mails and read `why`; add wanted categories to the prompt.
- Backlog: tune `JUDGE_PER_ROUND` / add `skip_senders`; beyond `JQ_CAP` the oldest drop (still stored).
- Store corrupted / rebuilt: missing queued mails are skipped (logged).
