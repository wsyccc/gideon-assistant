# Deals node pages · check and storage rules

> Main page `deals-node-page.md` (flow, read time, privacy, ops, build vs reuse); this page holds the detailed rules of `nodepage.check` /
> `KB.write_page` / `nodepage.run` (split for the one-page limit). Code `src/gideon/deals/nodepage.py`, `kb.py`; tests
> `tests/test_deals_nodepage.py`.

## Code check (`check`; rejection reasons fed back to the same tier twice, then the next tier)

- refs may only be the node's **currently active** entries, each assigned to exactly one play; 〔O<id>〕 cited in text belong to that play
  (overview may cite all).
- **Clause-by-clause**: sentences (。;!? newline) split into clauses on full-width commas / 、 / "ASCII comma + space" (the thousands
  separator in `$3,000` does not split); a clause naming 〔O<id>〕 is checked only against those entries; an id named earlier in a sentence
  governs following clauses until another id is named (「〔O3〕,返 $300」 "〔O3〕, $300 back"); clauses without ids use the whole play
  (⛔ attributing another entry's end date / amount in the same play).
- Amounts / points / percentages with units (`gate.money`) must be in the cited entries' text; or = one amount from the **reward text**
  (reward / title) − one **fee** (amount adjacent to annual / monthly / service fee words, `FEE_RE`; net = reward − annual fee); a
  percentage = a reward amount ÷ a **threshold** (adjacent to spend / deposit / minimum / monthly-fee words, `SPEND_RE`; same currency,
  ±0.5 pp). Numbers after "net / profit / take-home" words accept only the reward itself or reward − fee (⛔ a $100 spend threshold
  written as "net $100"). ⛔ sums ("$200 cashback + $50 fee" → $250); ⛔ arbitrary differences ("spend $500 − fee $50").
- Dates must be these entries' start / end / seen / first-seen / source dates or written in the text; a date adjacent (before or after) to
  "ends / expires / deadline" words must be an entry's end date.
- ⛔ links / URLs; ⛔ relative times (today / next week / this month / this year / N days left / ending soon — pages are stored and read days
  later); referral codes must be in the source text; entries not yet started ⛔ claimed available now (`gate._claims_now`); fields and the
  total have length caps (`CAPS` / `MODEL_TEXT_MAX`).
- Conflicts: `what` checked the same way (⛔ links / other ids); 2–3 claims each, `ref` in the play, `day` only a day "someone said it"
  (source / change / seen / first-seen dates, `_evidence_days`; ⛔ end / start dates passed off as such); each claim is checked against
  **that entry's value on that day** (`_as_of`: fields changed after the day use the pre-change value; ⛔ swapping old and new claims and
  dates), verbatim (⛔ derived); the gain field ⛔ uses historical amounts.
- Fabricated conditions without numbers ("no identity verification needed") are not checked yet; tracked as a follow-up.

## Storage (`KB.write_page`)

- Touches only page columns; the code summary `summary` remains (fallback); the entry hash is recomputed before writing, and if entries
  changed during generation nothing is stored (rewritten next round).
- Before storing, `kb._flat`: line separators like U+2028 become spaces (`backlogdb.Pg.run` splits results by line; one U+2028 made reading
  deals_node fail with JSONDecodeError for the whole batch), lone surrogates become ? (they break UTF-8 encoding).
- Read back hash and full text; mismatch = `UnknownWrite` (logged only; a hash mismatch at read time falls back to the code summary, no
  external side effects).
- Only `deals-kb-ingest` and `kbctl.py summarize` write pages, both under the same `ingest.lock` (⛔ a writer paused after re-checking the
  hash overwriting a newer page the other just wrote); the lock is host-local, so `summarize` writes only on the host where the scheduled
  job is registered (`config/services.toml` host, server).

## Failures and time (`nodepage.run`)

- `page_failed` records tries and reason for this entry set (reset to 1 when entries change); no more tries after `max_tries`; only counted
  when the model actually returned something that was judged (rejected / timed out / errored); no usable tier (skipped / unavailable /
  rate_limited / auth) or not called because time ran out ⛔ counts (retry next round).
- A DB read error on one node (incl. JSONDecodeError from old text containing U+2028) affects only that node, ⛔ aborts the round.
- Whole round at most `RUN_BUDGET_S` (15 minutes; shares `ingest.lock` with extraction, ⛔ overrun into the next half-hour collection,
  which would be skipped); if less than one call's worth remains (`MIN_ATTEMPT_S`) none starts, each call's timeout capped at the remainder.
