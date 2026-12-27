# Session transcript / banner / codex window judgement moved to the account pool

> Interface and unreachable convention: `pool-client.md`; failure / rate-limit text judgement: its "Failure / rate-limit judgement" section.

`dev/quota.py` no longer imports `model_accounts` (one row less in `LEGACY_IMPORTERS`); no local transcript / banner / ratelimit / Cloudflare word lists:

| Local function | Pool call | Unreachable |
| --- | --- | --- |
| `quota.session_state(path, now)` | `classify_output family=claude transcript_text` (only the file tail ≤ 250 KB, pool cap 256 KiB) → `result.session {state, at, resets_at, limit_type, detail, uuid, cloudflare}` (`poolclient.judge_transcript`) | `SessionState(UNKNOWN)` |
| `quota.classify_record(rec)` | same with `transcript_record` (only user / assistant records) | UNKNOWN |
| `quota.parse_banner_reset(text, now, tz)` / `claude.py` reading the banner after a run | `resets_at` of `classify_text scope=banner` (`judge_text(..., tz, now)`) | None (callers use their default waits) |
| `quota.is_cloudflare(text)` / relay's Cloudflare backoff | the `cloudflare` flag of `classify_text` / `session` (`kind` is still overloaded, separate from 529) | False / `cloudflare=False` |
| `codexdev.limit_reset(rate_limits, at)` | hand the `token_count` event as is to `classify_text family=codex scope=tail`, take `resets_at` (pool computes by the full window; event time `at` is that record's timestamp) and `rate_limits.windows` (locally only 300 / 10080 minutes are labelled five_hour / seven_day) | (None, "") |

- Empty transcript (unreadable / no content) = `EMPTY`, the pool is not asked. `UNKNOWN` is `quota`'s own 8th state: relay `step()` / after resume judging it = record a `state_unknown` event, sleep a tick and re-judge, ⛔ not progress, ⛔ no resume, ⛔ no fallback to local criteria; after `UNKNOWN_STATE_MAX` consecutive (120 ticks ≈ 1 hour) still undecidable, write blocked and hand to a person (a last record over 250 KB that can't be handed over is also UNKNOWN); `sleep_until` doesn't treat it as "someone else resumed it".
- Kept local (not criteria): reading the file tail, `find_session_file` (glob), selfheal recognizing the "Cloudflare 临时拦截" marker that dispatch writes itself and the block-page boilerplate (`selfheal._CF_PAGE`, synchronous offline, so block-page stalls are not pushed to Alex as human matters even when the pool is unreachable), and ask's "the whole thing is one banner" only asks the pool for single-line output without Chinese (the pool returns just the matched line, no position).
- Replay differences: a CF block page was previously judged TRANSIENT first by `quota.classify_record` via `error=authentication_failed` + body, now by the pool's `cloudflare` flag; TRANSIENT of codex / agy sessions no longer carries the Cloudflare flag (their `detail` doesn't go through the pool transcript interface, ordinary transient backoff). Codex workspace out of credit (`workspace_*_credits_depleted`) is still treated by the pool as an ordinary rate limit (not done on the pool side).
