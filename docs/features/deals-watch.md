+++
id = "deals-watch"
title = "Deals watch"
summary = "Scheduled read-only fetch of deals.toml sources, pushed to Alex via Elsa: forum heat threads with summaries, zsxq all, Hotmail only if the model says worthwhile; alerts on fetch failure."
expert = "gideon-deals"
paths = ["services/deals_watch/**", "config/deals.toml"]
design = ["docs/design/deals.md", "docs/design/deals-heat.md", "docs/design/deals-digest.md", "docs/design/deals-zsxq.md", "docs/design/deals-hotmail.md", "docs/design/deals-watch-wiring.md", "docs/design/deals-mail-judge.md"]
tests = ["services/deals_watch/test_watch.py", "services/deals_watch/test_digest.py", "services/deals_watch/test_zsxq.py", "services/deals_watch/test_hotmail.py", "services/deals_watch/test_mailjudge.py"]
+++
- HTTPS GET to the registered host only, ≤2MB; DTDs rejected; XML decode failure = `format`.
- Dedupe: first run = baseline; compare ids; unmatched items also marked seen; no overlap -> "may have missed". Keywords `kw_hits` (English whole-word, Chinese substring).
- Push `deals` (gate-safe body with links, `deals-push.md`): batch + request ID saved first; recovery by executor receipt (unsent / failed -> requeue; delivered / unknown -> pushed).
- ≤ `MAX_PER_PUSH` per push; dev sessions without `--real` = dry-run (draft state). Alert `deals.ops` after `ALERT_AFTER` failed rounds, once per source per day.
- Heat queue: capped requeue (`deals-heat.md`); summaries `deals-digest.md`.
- Login sources (`deals-zsxq.md` / `deals-hotmail.md`): credentials only in the secret store / memory; rejected 2 rounds -> one Elsa notice per credential.
- Mailbox `ReadOnly`: EXAMINE / SEARCH / FETCH PEEK only, dedupe by Message-ID; pages / mails stored locally 0600 (real rounds).
- Mail `judge` (`deals-mail-judge.md`): queue -> model reads, code verifies quotes -> push if worthwhile (daily cap); offers to the KB.
