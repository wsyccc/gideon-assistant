# Deals KB · model-written node pages

> Feature card `docs/features/deals-kb.md`; code `src/gideon/deals/nodepage.py` (materials / prompt / code check / page assembly / model
> call / one round), `kb.py` (`write_page` / `page_failed` / `summary_view` / page selection in `search`); columns in migration
> `0026_deals_node_page.sql`; config `[node_page]` in `config/deals_kb.toml`; call site registered as `deals-node-page` in
> `config/agent_uses.toml`. KB: `deals-kb.md`; extraction: `deals-extract.md`.
> Note: `deals-digest.md` is the **pushed** per-thread digest (a different thing, `services/deals_watch/digest.py`).

Requirements: one page per catalog node — available deals, gain amount / percentage, how to do it, caveats and risks, currently active
entries with end dates, recent updates; one play from many sources merged into one write-up, conflicts shown as both claims with dates;
rewritten when entries change; code verifies every 〔O<id>〕 / amount / end date on the page is in the KB and active. Chain skips Qwen:
Codex (codex.default) → Claude fallback.

## How it runs (server, last step of each `deals-kb-ingest` round; ops `kbctl.py summarize`)

1. **Find nodes** (`pending`): has active entries, `deals_node.page_hash` ≠ the entry hash at read time (same as `KB._items_hash`: entry
   id + version + read-time status + reason), and failures for this entry set below `max_tries`. Most recently corroborated first, at most
   `max_per_run` per round (Codex xhigh takes 1–3 minutes each).
2. **Materials** (`entries`, `scrub_for_cloud` before the cloud, checks use the same copy): active entries (≤12) with title / merchant /
   reward / conditions / content / six steps / start-end / seen dates / credibility / YMMV, sources (category + date, ⛔ links and post
   excerpts), field-change history (before / after + date of the source that caused it — older conflicting claims live here).
3. **Reuse**: material fingerprint (`page_input`) = last time and the last result still passes `check` → no model call, re-stored under the
   new hash (e.g. a re-fetch of the same source only bumped versions).
4. **Model** (`make_agent`, `REVIEW_CHAIN` tier by tier, tools=none): groups plays, returns
   `{"plays": [{name, refs, gain, how, risks, conflicts}], "overview"}`.
5. **Code check** (`check`): ids only from the node's currently active entries, clause-by-clause checking against the named entries only,
   amounts with units in source text (or reward − fee / reward ÷ threshold), dates / end dates in the KB, ⛔ links / relative times /
   referral codes not in the KB, conflicting claims checked against the value on that day — details in `deals-node-page-check.md`.
6. **Assemble** (`render`): the model's sections + code-listed "active entries and end dates" (`status_note`; end dates ⛔ from the model),
   "recent updates" (last 5 `deals_history` events: new / which fields changed / status changed), "recently expired".
7. **Store** (`KB.write_page`): touches only page columns (the code summary remains the fallback); not stored if entries changed during
   generation; line separators cleaned; read back; server only, sharing `ingest.lock`. Failure counting (rate limits and `unknown`, i.e. the pool cannot be reached, excluded), whole round
   ≤ 15 minutes — details in `deals-node-page-check.md`.

## Read time (what Elsa sees)

`KB.search` → `summary_view`: the stored page is returned only if its `page_hash` equals the entry hash computed now (`summary_by = "model"`),
otherwise code composes one (`"code"`: entries changed again, an end date passed, not written yet). One query returns model pages for at
most `kb.DIGEST_NODES_MAX` nodes (those with the most active entries), code summaries for the rest (category-level queries hit many nodes;
full pages would overflow context). If the serialized result exceeds Elsa's tool-result limit (`gateway.slim.TOOL_LIMIT`) minus the executor
wrapper and first-use usage-card margin (`kb.TOOL_WRAP_MARGIN`; beyond it top-level keys are truncated evenly, the receipt is cut and
offers / answer disappear), `kb.fit_pages` swaps the longest model pages back to code summaries (shared by `deals.search` and
`kbctl.py search`). Errors reading a model page degrade to the code summary, ⛔ fail the query. Migration 0026 not run: no page key on the
read side = code summary; on the write side `page_ready` is false and the whole step is skipped (⛔ wasted model calls). Elsa's answer still
passes the output gate (`gate.problem`, one offer per line with id).

## Privacy

Materials are already-curated entries (member names scrubbed at extraction); sources are category + date only, ⛔ WeChat / Zsxq
`<kind>:<group>:<msg>` links or post excerpts; everything passes `scrub_for_cloud`.

## Operations

`bin/gideon-python services/deals_kb/kbctl.py summarize [--node N] [--max N] [--force] [--dry-run]`: same as the scheduled step; `--node`
limits to one node / category, `--force` (requires `--node`) rewrites regardless, `--dry-run` calls the model and prints the page without
writing (no lock, runs on any host); writes only on server; scheduled job running → rc 1, retry later; any node not written / not stored
because entries changed also → rc 1. Logs `<state dir>/deals/kb.log` (ops) / `ingest.log` (scheduled). Inspect a stored page:
`kbctl.py search --node N` (`nodes[].summary_by`).

## Build vs reuse

- Options: ① hand Elsa the node's raw entries and let her summarize (no page); ② LlamaIndex DocumentSummaryIndex / summary tree (one
  summary per node); ③ in-house: material numbering + runner + code checks on numbers / ids / dates + code-listed end dates.
- Maintenance: ② active but binds its own model client, bypassing Gideon's runner (not allowed);
  ① zero maintenance but Qwen summarizes on every query, slow and with no number checks.
- License: LlamaIndex MIT; ①③ no new dependencies.
- Safety: ② another dependency set and egress path; ③ only the existing runner, materials exclude posts and private links.
- Decision: in-house — what matters is "ids on the page are active, amounts and dates are in the KB, end dates listed by code"; existing
  summarizers generate but do not verify.

## Sources of truth and polling

- Truth = KB entries (`deals_offer` / `deals_source` / `deals_history`, themselves sourced from posts / official pages); pages are derived
  and invalidated as soon as entries change (hash).
- Polling: `deals-kb-ingest` every 30 min rewrites nodes whose entries changed; `deals-kb-sweep` marks expiries daily, changing hashes,
  and the next ingest rewrites.

## Deriving facts that change

- "Today" in the family time zone; status / reason re-derived at read time and part of the hash — reaching an end date, start date or
  stale invalidates the old page. Pages ⛔ contain relative times, only concrete dates, so a page stays correct when read days later.

## Agent fallback

- Both tiers fail / reject → nothing stored, Elsa reads the code summary (`kb.render_summary`, rewritten on every change); the same entry
  set stops being retried after `max_tries`.
- Grouping / gain / conflicts are agent work; code only checks ids, numbers and dates, and lists end dates itself.

## What will change / when things break

- Tight quota: lower `[node_page] max_per_run` (0 = off); pages too long / short: `CAPS` / `MODEL_TEXT_MAX` / `MAX_VALID`.
- Checks too strict (model keeps getting rejected): see `deals_node.page_note` (last reason), relax that rule in `check` with a test;
  ⛔ change the prompt so it avoids numbers just to pass.
- Number-free claims in "how" / "risks" (e.g. "no identity verification needed") are not checked yet; tracked as a follow-up.
- Wrong page: `kbctl.py summarize --node N --force`; wrong entry: fix the entry first (`kbctl.py add` with a new source), the page then
  invalidates and is rewritten.
- The methods KB reuses `nodepage` checks (amounts / dates / relative times) if it gets node pages.
