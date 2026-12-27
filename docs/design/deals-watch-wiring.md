# Deals watch production wiring: per-thread summary model + Hotmail store-only

> Main doc `deals.md`; the summary itself (thread reading / prompt / code checks / rendering) `deals-digest.md`;
> mailbox reading `deals-hotmail.md`. Code `services/deals_watch/watch.py` (`main` / `make_agent` / `_local_store` /
> the notify branch of `run_source`), `hotmail.py` (`store_*`).

## Why this page exists

Per-thread deep summaries were built into `run(…, agent=)` and tests only exercised `run(agent=…)`; the production
entry `main()` never passed `agent` / `archive`, so cron heat pushes carried only titles and stats for over a week.
Around the same time the Hotmail source went live pushing everything by default, sending marketing mail to the owner.
Lesson: test the real entry point, not just the inner function.

## What main() wires (locked by tests)

- `agent=make_agent()`: for both real rounds and dev-session dry-runs (dry-run shows the summaries it would push);
  `archive=<state dir>/deals/digests.jsonl`, `cache=_local_store`, `inbox=_kb_inbox` and `mailbox` (the store
  directory read and written by mail judging, `deals-mail-judge.md`) only on rounds that write real state (dry-runs
  never mix into the real copy). The same agent serves mail judging (`keys` / `task` / `post_s` swapped to its own;
  shared per-round time limit via `agent.left()`).
- Locks: `test_watch.py::test_main_cron_entry_wires_local_first_agent_and_pushes_digest` **calls `main()` directly**
  (as cron does: no args, not in a dev session) and asserts the first tier is local, each pushed thread has what / how /
  risk / discussion / reply quote / post link, `digests.jsonl` was written, and the log has a summary line.
  `test_main_passes_every_optional_hook_of_run` enumerates the "None = disabled" hooks from `run`'s signature; on real
  rounds main must not miss any (a hook added to run later but not wired in main turns it red).
- Similar audit: `ingest.py main` wires the extraction / enrichment / node-summary / method-extraction models;
  `kbctl.py summarize` defaults to `nodepage.make_agent`, `sweep` calls no model; `live.py main` wires `make_agent`;
  `methodctl.py` defaults to `mextract.make_agent`. Only watch had been missed. New zsxq topics in `run_source` are
  not summarized by design (no thread reader yet), not a wiring gap.

## Model (`make_agent`, registered as `deals-digest` in `config/agent_uses.toml`)

- **Local first** `runner.CHAIN` (local model on friday -> Codex codex.default -> Claude claude.default). Design
  decision: prefer local models wherever they are good enough. Measured on one thread (first post + 25 replies): local
  253 s, Codex 59 s; both outputs were usable, both rejected by `digest.check` only for listing 4–5 `unsure` items ->
  the prompt now states "at most 3" (locked by `test_digest.py::test_prompt_states_list_limits_*`).
- Each tier runs separately via `run_agent(task, chain=(this tier,))`, `tools=none`, `priority=background`,
  `required_keys=digest.MODEL_KEYS` (written by code when heat read no replies). Output first goes through
  `digest.tidy` (trim `unsure` to the first 3, saving a retry), then `digest.check`; rejected -> reason appended to the
  end of the prompt (outside the fence, `digest.retry_note`, fence markers removed), same tier retries once -> then the
  next tier. No valid JSON (Claude tier records failed; failed on other tiers = really broken, switch tier) -> same tier
  retries once with format requirements. Tier unavailable / rate-limited / timed out -> next tier directly (on timeout
  the runner returns immediately without switching accounts; only rate limits / auth failures switch accounts). The
  local tier gets raw text; cloud tiers get `scrub_for_cloud` output; the Claude tier is skipped if the prompt exceeds
  `DIGEST_PROMPT_MAX_BYTES`.
- Time: `DIGEST_POST_S` (12 min) per thread, `DIGEST_ROUND_S` (25 min) for all threads in a round; each tier reserves
  `DIGEST_RESERVE_S` for each later tier (`runner.active_chain`, without claude after month end; at most `DIGEST_RESERVE_TIERS`), and if the local tier has less than `DIGEST_MIN_S` left it goes straight to the
  cloud; a single call ≤ `DIGEST_ATTEMPT_S`. Cron enters every 30 minutes with `watch.lock` mutual exclusion; a slow
  round makes the next one log "previous round still running".
- All failed / time used up: the thread is still pushed with title + link and "没总结:没总结出合格的结果" (no summary: no valid result); never
  invent
  (fallbacks in `deals-digest.md`).
- Log (`watch.log`): one line per call (tier, attempt, seconds, passed / failed code checks / no result (timeout)); one
  line per thread (first post + N replies read, summarized by which tier in how long, or why not).
- Still open: web access for cloud tiers to look up jargon / terms (runner cloud tiers have no web access); per-thread
  summaries for zsxq and other sources.

## Hotmail store-only (`notify = false`)

- Source option `notify` (default true); false is only allowed for `kind = "hotmail"` (other sources have nowhere to
  store locally; registry validation rejects it). The recommended setup is `judge = true` + `notify = true`: only mails
  the model judges worthwhile are pushed (`deals-mail-judge.md`; `notify = false` + `judge` = judged but never pushed).
- Still read-only every 30 minutes, deduped by Message-ID; **new mails stored locally** in
  `<state dir>/deals/<source id>.mails.json` (`hotmail.store_put`: newest first, keeping the latest `STORE_MAX` mails,
  subject / sender / time / web link / summary / first `STORE_TEXT_MAX` chars of body; atomic 0600 write, no temp files
  left; same Message-ID overwrites; old mails from other mailboxes are not mixed in; corrupted -> rebuilt from this
  batch; unreadable (disk / permissions) -> never overwritten), marked seen, never pushed via Elsa. **Mails that failed
  to store keep their content (body truncated) in state `store_pending`** and are stored next round together with new
  mail (not lost even after rolling out of the inbox window; same in push mode). Pending pushes from before the
  setting changed are marked seen and not pushed. `notify = true` pushes as before, and new mail is stored as well.
  `--peek` shows "store" for it and 0 pushes. The source id must be usable as a filename (checked at registration via
  `hotmail.store_id_ok`).
- Expired-grant / refused-login reminders continue (without re-authorization nothing can even be stored). Deals live
  search reads from this store (source table in `config/deals_sources.toml`).
- Locks: `test_hotmail.py::test_notify_false_never_pushes_new_or_old_pending_and_stores_new_mail`, `test_store_put_*`,
  `test_local_store_*`.

## Evaluation of existing solutions

- Model calls only via `gideon.agents.runner` (`safety.agent-via-runner`); full-sync mail tools (Thunderbird /
  offlineimap) would store the whole private mailbox. Decision: build it — the wiring was our own bug; the store keeps
  only summaries and body heads of new marketing mail as stdlib JSON.

## Source of truth / derivation / fallback

Source of truth = the forum post / original mail; summaries are model paraphrases with links and verbatim quotes; the
mail store is a copy. Timeouts are computed from remaining time (`DIGEST_*`), never hard-coded; which posts were read is
computed by code. Code does everything except the plain-language summary; if all tiers fail, title + link are pushed
with a "no summary" note. Monitor `watch.log` summary lines and service-health (alerts after 6 hours without a run).

## What may change / failure handling

- Local model replaced / slower: persistent timeouts -> tune `DIGEST_MIN_S` / change the chain (ask the owner first).
- The same rejection reason recurs: make that requirement explicit in the prompt (origin of the `unsure` limit).
- The owner wants certain senders pushed: `notify = true` + `match = "keywords"` + `senders`.
