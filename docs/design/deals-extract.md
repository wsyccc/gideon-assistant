# Deals (撸毛, "deal hunting") KB · extraction pipeline

> Feature card `docs/features/deals-extract.md`; code `src/gideon/deals/extract.py` (material numbering / prompts / code checks / mapping to
> `KB.put` arguments / model calls), `src/gideon/deals/raw.py` (raw-message table + inbox), `services/deals_kb/ingest.py` (scheduled job
> `deals-kb-ingest`); table `0025_deals_raw.sql`; config `[extract]` in `config/deals_kb.toml`; call site registered as `deals-extract` in
> `config/agent_uses.toml`. The KB itself: `deals-kb.md`.

Requirements: every offer has detailed steps (apply / link or code / spend condition / time limit / reward posting / pitfalls) + end
date + recorded time; gaps are filled from linked terms pages or web search with per-field sources, else "not found"; raw text, results
and fill sources stay on the NAS (WeChat text scrubbed of member names before going to the cloud). Chain skips Qwen: Codex → Claude.

## Flow (server, cron `17,47 * * * *`)

1. **Collect** (code):
   - US-card forum heat threads: when `deals-watch` detects heating up (`run_heat` fresh), it drops the thread into a local inbox
     `<state dir>/deals/kb-inbox.jsonl` (only on the round that writes real state; a failed drop is only logged, ⛔ never affects pushes).
     `ingest` reads the OP + latest 25 replies via the same read-only path (`watch.read_topic`). Unreadable items stay for the next
     round; dropped and logged after `MAX_READ_TRIES`.
   - RFD Hot Deals: Atom feed (`watch.fetch_real`, same-host https, ≤2MB, expat rejects DOCTYPE); each entry's Atom-namespace `<content>`
     is the OP (⛔ the `<media:content>` image with the same local name).
     Collected only if the title matches `[extract] rfd_keywords` (site-wide hot deals are mostly product sales, not catalog offers).
     Silent, ⛔ no push.
   - Raw text goes into NAS `deals_raw` (dedup on `source_id + item_key`): `body` = human-readable full text, `meta` = structured thread.
2. **Extract** (model, `extract.make_agent`): at most `max_per_run` per round. Code numbers the materials: 〔1〕 OP, 〔2〕+ each reply
   (floor number, author, time, permalink). The prompt gets the catalog node list + existing entries in related nodes (same offer →
   `same_as` = its id, checked against the list, stored via `KB.put(offer_id=…)` — this is the multi-source dedup). Chain
   `runner.REVIEW_CHAIN` (Codex `codex.default` → Claude `claude.default`), tools=none; each tier's answer goes through `extract.check`,
   rejection reasons are fed back to the same tier, then the next tier.
3. **Code check** (`check`, per tier): keys complete; offers ≤ `MAX_OFFERS`; node in catalog; `same_as` in the list; dates are real; every
   filled field (incl. `steps.<key>`) cites an **existing** material number in `src`; amounts (with unit, `gate.money`) and dates
   (`gate.dates_in` + US `MM/DD/YY(YY)`, `dates_cited`) must appear in **the passages it cites** (⛔ the union of all materials); sloppy
   regions (`"us, ca"`) normalized by code. `lookups` / `query` never cause rejection: `good_lookups` keeps only https URLs that appear
   verbatim in material text and are not the material's own link.
4. **Fill** (code + model): still-missing fields (conditions / reward / end date / six steps) → code reads lookup pages (https, public host,
   ≤2MB, `MAX_PAGES`; redirects may cross hosts — delta.com/reserve150 → apply.americanexpress.com — but every hop passes `safe_link`,
   `SafeRedirect`) + one web search (`web.search`, query via `live._scrub`; keep only results whose title / snippet mention the merchant
   or a catalog alias, the merchant's official site always kept), numbered as new materials 〔k〕+. The second model call returns only
   `fills` (which offer, field, value, cited new material), checked the same way (only originally missing fields, only new materials).
   Failed fill still stores (missing = "not found"); offers the source says have ended are not filled.
5. **Store**: field source = link of the passage that alone supports the value (`order_src`); missing = "not found" (`kb.NOT_FOUND`,
   ⛔ overwriting existing steps on merge); `same_as` must be in the same node (`KB.put(offer_id=)` ignores node); without `same_as` use an
   independent key "raw message + index" (⛔ auto key: two editions of a same-named promo would overwrite each other); source title is the
   offer's own (⛔ an "ended" word in the thread title expiring every offer). Always `KB.put`.
6. **Record**: write the result to `deals_raw.result` (extracted) first, mark unknown ("storing") before KB writes, done only when all are
   written; `KB.put` DB error (before writing) → back to extracted, next round re-stores from the saved result (⛔ no model call);
   `UnknownWrite` / killed mid-way → stays unknown, ⛔ never rerun.
   Page reads: peer IP verified public after TCP connect (`PublicHTTPS`, defeats DNS rebinding), page ≤ `PAGE_TOTAL_S` s, source =
   post-redirect URL. URLs / dates / point amounts / codes in text fields must be in the cited material; `reward_cad` must be a plausible
   CAD amount from the reward text; nothing stored → failed (re-extract next round).
7. **Node pages**: at the end of a round, rewrite model summaries for nodes whose entries changed (`[node_page]`, `deals-node-page.md`);
   DB errors only affect that step.
8. Method extraction: see `deals-methods-flow.md`.

## Privacy

- Forum posts are public, author names kept; every prompt passes `scrub_for_cloud` before going to the cloud.
- WeChat groups: raw text only in `deals_raw.body`; `meta.chat` stores member names already replaced by aliases (map in `meta.members`);
  `chat_materials` uses only that (one message per passage, source `wechat:<group>:<msg id>`).

## Operations

`bin/gideon-python services/deals_kb/ingest.py run [--max N]` (scheduled), `collect` (collect only), `extract --url <thread URL> [--write]`
(extract one thread on the spot; stores only with `--write`), `show <raw id>`. Log `<state dir>/deals/ingest.log`.

## Build vs reuse

- Options: ① LangChain / LlamaIndex structured extraction (Pydantic parsers); ② instructor (function-calling extraction); ③ in-house:
  material numbering + runner + code-verified citations.
- Maintenance: ①② active, but each binds its own model client, bypassing Gideon's runner (order / accounts / credentials).
- License: MIT. Safety: ①② add a dependency set and another egress path.
- Decision: in-house — what matters is the code rule "which passage each field cites, and the amounts / dates really are there";
  existing libraries only validate JSON shape.

## Sources of truth and polling

- Truth = original post / official terms page; every field records its source link. Polling: new threads / RFD posts every 30 min;
  new sources merge (`KB.put`, newer wins, history kept); expiry judged daily by `deals-kb-sweep`.

## Deriving facts that change

- "Today" is given to the model in the family time zone (to infer year-less dates); end-date status is derived by the KB from today,
  ⛔ hard-coded in prompts.

## Agent fallback

- Both tiers fail / reject → item marked failed (tries + 1), retried next round, gave_up after `max_tries` and logged; ⛔ never store
  code-guessed fields.
- Extraction itself is agent work (is it an offer, reading jargon and replies that overturn the OP); code only verifies sources and numbers.

## What will change / when things break

- Hotmail: mails judged to contain offers enter the inbox with content; `mail_sources` stores them directly (kind email, `deals-mail-judge.md`).
- Too much input / tight quota: lower `max_per_run`, narrow `rfd_keywords`; too little: add keywords.
- Codex doing its own web search (once the runner supports it): pages it found are re-read and numbered by code before checking.
- Wrong extraction: `kbctl.py show O12` (field sources, history), `ingest.py show <raw id>` (raw text, result); fix via `kbctl.py add`.
