# Deals knowledge base: offer store

> Feature card `docs/features/deals-kb.md`; code `src/gideon/deals/` (catalog / kb / gate), `connectors/deals.py`,
> `services/deals_kb/kbctl.py`; catalog `config/deals_kb.toml`; table `0024_deals_kb.sql`. Sources and pushes in
> `deals.md`; cashback-portal comparison in `deals-portals.md`.

Requirement: deal information from all sources accumulates in a shared knowledge base that Elsa can answer from. Offers
have deadlines and must be marked expired on a schedule; Elsa must never give expired or wrong offers. Each item needs
detailed steps, a deadline and a recorded time. Both stores (offers / methods) have a catalog; Elsa reads catalog ->
node summary -> items and never free-searches the store.

## What this part does

- **Storage**: the gideon database on the NAS (same precedent as the school cache). An offer = node, merchant, title,
  content, conditions, steps (apply / link / requirement / time_limit / payout / caveats), payoff, region (CA / US),
  start / end date, status, confidence, per-field provenance; one row per source (link + fetch / post time +
  confidence + whether the source says it ended). Offers with the same key are merged: non-empty fields from a **newer
  source** overwrite, old values go to history; older sources only fill empty fields; "not found" never overwrites
  existing steps.
- **Status** (`kb.derive`, decided by code): superseded > latest source says ended / cut -> expired > end date passed ->
  expired > has an end date -> active > no end date -> unverified; unverified past the category's `stale_days`
  (telecom 30 days, card / bank bonuses 60…) with no new corroborating source -> stale. YMMV is only annotated ("some
  say it may not work"), never expiry: it means results vary, and marking expired would drop still-valid offers.
  "not dead / 没失效" does not count as ended.
- **Scheduled job** `deals-kb-sweep`: server daily at 08:20 UTC (just after local midnight; tzdata handles DST) writes
  statuses, keeps history and rewrites node summaries. **Re-judged at read time** (`effective`, downgrade only): even if
  the job did not run, Elsa never gets items past their end date.
- **Catalog**: two levels, category -> object, each category has an `other`; node summary = counts of valid / no end
  date / expired + one line per item (number, payoff, validity) + recent expirations, rewritten only when items change
  (hash). Model summaries: `deals-node-page.md`.
- **Query** `deals.search` (read-only): without a node, locate in the catalog from the question (merchant aliases first;
  if the same object is in several categories, pick the one whose category word also matches; category word only ->
  whole category); routed=none returns the catalog for her to choose; offer=O<number> drills down. Results include
  `answer` (built by code: three plain-language parts, ≤ 8 lines, one line per item with 〔O<number>〕, end date for
  valid ones, source links on detail lines).
- **Exit gate** (`gate.problem`): see the feature card; it checks the results of this turn's query (already re-judged
  for today). Still failing after one rejection -> use the code answer; the plain-language rewrite passes the same
  checks (`plainout.gate(check=, fallback=)`); deals questions never escalate to verify-then-answer, and when Qwen is
  unavailable they are not sent to a tool-less cloud model (it has no knowledge base and would answer from memory).
- **Exit-gate hardening**: detailed checks are in `deals-kb-gate.md` (one-page limit).
- **Write edge cases**: (1) `set_status` committed but read-back unreachable / erroring = `UnknownWrite`; read-back also
  checks `superseded_by` (a concurrent supersede pointing elsewhere must not report success). After a supersede is
  written, a failed summary refresh only warns; in `kbctl add` the supersede step always reports the new item number
  that was stored, whatever fails. (2) After per-field merge, start ≤ end is rechecked; a mismatch rejects the whole
  item (`KBError`, nothing written, never guess which is right). (3) Start date after today: status unchanged (active /
  unverified, not expired), reason "X月X日才开始" (starts on <date>), sorted after started ones; `status_note` leads with it; the code
  answer's "现在有 N 个有效" (N valid now) excludes it ("另有 K 个还没开始", K more not started yet); drill-down
  says "X月X日开始后再按上面的步骤办,现在还办不了" (follow the steps after <date>; not possible yet).
  The exit gate requires that line to carry the start date and forbids "现在就能办 / 已开始" (doable now / started) (`gate._start_ok` /
  `_claims_now`). The summary hash includes read-time reasons. (4) Source times are clamped to now on insert and in
  `ended_of` / `src_when` comparisons. A write with no response / ssh dropped = `UnknownWrite`. Old rows with start
  after end are read as stale.

## Live search when the store has nothing

If the store cannot answer (empty / all expired / no valid item mentions what was asked) -> `deals.search` starts a
background live search for Alex (forum tag RSS + web search); the answer says it is searching, and code DMs the leads
when done. Dedupe, per-status texts, measured sources and follow-ups (model curation + ingestion) are in `deals-live.md`.

## Feishu bot wiring (feishu-bot card)

`Turn.ask` passes `deals_question` to `agent.handle`; when Qwen is unavailable `deals_down` answers by querying the
store in code. Wiring details (plain-language rewrite / code drill-down / incidental store queries) in
`deals-kb-gate.md`; when the check fails: `deals-kb-gate-echo.md`.

## Split out (later work)

Methods / tips library (second store + review), image reading, semantic search (local embeddings).
The extraction pipeline is live (`deals-extract.md`): source text -> model extracts offers -> `KB.put`; manual entry
via `kbctl.py add` still works. When a source carries `judged` (the model decided from context whether it ended),
`clean_source` follows it instead of keyword-scanning the summary.

## Evaluation of existing solutions

- Candidates: vector-store retrieval (LlamaIndex / Qdrant), manual notes (Notion / Obsidian), existing deal sites as
  the knowledge base, or NAS PG tables + code-derived status + exit gate. Retrieval and deal sites ignore validity
  (exactly the risk to prevent); notes need manual upkeep; another service would hold family content.
- Decision: build it — the key is two code checks, "never answer expired" and "answers come only from the store";
  data is small, so PG tables in the existing NAS suffice.

## Source of truth / derivation / fallback

- Source of truth = original posts / official terms; the store is a curated copy with source links and fetch times,
  refreshed by the daily sweep and by extraction merging new corroboration.
- "Today" uses the family time zone (valid through the end date); "seen on X" = latest corroborating day.
- No new model calls: invalid answer -> one rejection -> code answer; never queried -> code queries; store unreachable
  -> "cannot check right now", never an answer from memory.

## What may change / failure handling

- Categories / merchants: edit `config/deals_kb.toml`; move items before deleting a node (the sweep lists orphans).
- Deals detection too broad / narrow: adjust `[gate] keywords` (tests lock everyday questions as non-deals).
- Wrong status: `kbctl.py show O12`; fix via `kbctl.py add` (new source) or `supersede`.
- `UnknownWrite`: never rerun, `show` first. Schema changes go in a new migration (never edit 0024).
