# Deals methods / techniques KB (second knowledge base)

> Feature card `docs/features/deals-methods.md`; code `src/gideon/deals/methods.py` (catalog / status / store / query), `mextract.py`
> (distillation + checks), `manswer.py` (code answer + per-line gate rules), `services/deals_kb/methodctl.py` (ops); catalog `config/deals_methods.toml`; table `0028_deals_method.sql`. Offer KB: `deals-kb.md`; extraction: `deals-extract.md`.

Requirements: a catalog "play topic → channel / merchant" (gift cards → Canadian Tire / Dollarama / Shoppers; MS (manufactured
spending); retention; point transfers); methods distilled from many conversations (what, conditions, steps, risks, timestamped sources,
first / last mention, latest feedback); scheduled review (dead / cut / bans → dead or lower credibility with evidence; silence → review);
Elsa answers read-only behind the offer KB's output gate, stating dead methods plainly. Chain skips Qwen: Codex → Claude.

## Methods vs offers

Offer = time-limited promotion (has an end date: sign-up bonus, a promo period), in `deals_offer`. Method = repeatable technique (which
card to buy gift cards with at Canadian Tire for CT Money, calling for retention, Amex MR → Aeroplan ratios and timing): no end date,
**whether it works depends on what people said most recently**. So status follows feedback, not dates.

## Catalog (`config/deals_methods.toml`, code `methods.load`)

- Two levels: `[[topic]]` play topic → `[[topic.channel]]` channel / merchant; node id = `<topic>/<channel>`, every topic must have `other`;
  topic ids ⛔ collide with offer KB categories (`deals.search`'s node parameter is shared by both KBs; tested). `review_days`: no mention
  for this long → review; `risk_days`: a ban / blacklist report within this window → risky.
- Question detection (`MethodCatalog.is_question`; too broad drags everyday questions into the deals gate): ① a topic `keywords` hit
  (only unmistakable play words: MS, 刷消费 "manufactured spend", retention, 转点 "point transfer"); ② an `[ask]` method word
  (玩法 "play" / 技巧 "trick" / 怎么刷 "how to run spend") + topic alias / channel name / deals word; ③ topic alias + a channel of the same
  topic (「Shoppers 礼品卡」). A lone 礼卡 / 礼品卡 ("gift card") or 方法 ("method") ⛔ counts (redeeming a gifted Amazon card;
  a child's study methods).
- Routing (`route`): channel-name hits first (a channel name shared by several topics: the one whose topic word also hit ranks first);
  topic word only → the whole topic; neither → return the catalog to choose from.

## Storage (NAS gideon DB, migration 0028)

- `deals_method`: title, what it is, conditions, detailed steps (ordered list), risks, gain (verbatim), regions, status, reason, per-field
  source / time, first / last mentioned.
- `deals_method_source`: one row per source conversation (link to that post / message, conversation time, verdict, verbatim evidence
  ≤ 300 chars, deals_raw id), deduped by (method, link). verdict: mention / works / dead / cut / ban (account banned / closed) / blacklist.
- `deals_method_history`: create / field change / status change; status-change reasons carry evidence (date, quote, link).
- `deals_method_raw`: method-extraction progress per raw message (same raw text `deals_raw` as offer extraction).
- Writes (`MethodKB.put`): repeated writes of the same conversation — feedback beats mere mention (regardless of order), between feedbacks
  the later one wins, at equal times the worse one wins; fields compare freshness by their own evidence time (equal values still advance
  the time); a method_id / key pointing at a superseded row follows superseded_by to its successor; cross-node methods, >30 sources,
  over-length fields, U+2028 / NUL in key / link are rejected or cleaned before writing (⛔ truncation); read-back must equal this exact
  version. Without a key: node + title (keeping $ % units).

## Status (`methods.derive`, code; same function at write, review and read time)

1. Superseded → superseded.
2. The **latest** effectiveness feedback (works / dead / cut) is dead / cut → dead ("someone said on <date> it's dead / cut"). Mixed
   verdicts at the same time → dead. A later "it worked" → back to active (plays often revive with a tweak).
3. Last mention (any verdict) older than the topic's `review_days` → review (⛔ recommended as active).
4. A ban / blacklist report within `risk_days` → risky (active but lower credibility; answers must mention the risk).
5. Otherwise active: "someone said on <date> it works" (has works) or "mentioned on <date>".
- Credibility (read time): risky / review / dead / single conversation with no works → low; works from two or more distinct conversations
  → high; else medium.
- Scheduled review `MethodKB.sweep`: part of `deals-kb-sweep` (`kbctl.py sweep`, daily after local midnight); re-derives every row for
  today, persists changes (version-checked) with evidence in history; skipped if the migration has not run. The extraction pipeline writes
  new feedback into sources each round and re-derives on write (same function, so the two never disagree).

## Distillation / query / output gate

See `deals-methods-flow.md`: distillation from `deals_raw`, `deals.search` routing (lib = methods, 〔M<id>〕 refs), per-line gate rules.

## Build vs reuse

- Options: ① dump group chat / forum text into a vector store (LlamaIndex / Qdrant) for retrieval-augmented answers; ② hand-curated
  Notion / Obsidian notes; ③ existing deals wikis (US-card forum highlights, Doctor of Credit's MS guides) as the KB; ④ in-house: NAS
  PG tables + code-derived status from feedback + output gate.
- Maintenance: ①③ cannot tell whether a play still works today (latest feedback / cut / bans) — the exact risk to guard against; ② manual.
- License: LlamaIndex / Qdrant MIT / Apache-2.0; ③ is website content, cannot be copied wholesale.
- Safety: ① a new always-on service holding chat content; ④ existing NAS PG, no new services.
- Decision: in-house — status derived by code from latest feedback, dead ones said plainly, answers only from the KB; none of the
  options do this. Reuses the offer KB's material numbering, checks and output gate.

## Sources of truth and polling

- Truth = raw conversations (`deals_raw`, NAS) and links; the KB is a curated copy with link, time and quote per source. Polling: new conversations extracted every 30 min (new feedback re-derives status), daily review (long silence → review).

## Deriving facts that change

- "Today" in the family time zone; status recomputed each time from "latest feedback + last mention + topic days", ⛔ hard-coded;
  "someone said on <date> it works" = date of the most recent works conversation.

## Agent fallback

- Both tiers fail → raw message failed, retried, gave_up at the cap (logged); ⛔ code-guessed methods. Elsa's answer fails → rejected once → code-composed answer; DB unreachable → say plainly it could not query.

## What will change / when things break

- New topics / channels: edit `config/deals_methods.toml` (committed); move entries before deleting a node.
- New sources (WeChat groups / Zsxq / Xiaohongshu): each writes into `deals_raw`, method extraction follows automatically; WeChat text
  still goes through `extract.redact_members` before the cloud.
- Wrong status: `methodctl.py show M3` for source conversations and history; add feedback manually via `methodctl.py add` (with source).
- Tight quota: lower `[extract] max_per_run` (0 = off).
- Unclear write = `UnknownWrite`, ⛔ rerun, `show` first. Schema changes go in a new migration (⛔ edit 0028).

## Operations

`bin/gideon-python services/deals_kb/methodctl.py index | show M3 | search [--node N] [--query Q] [--method M3] | sweep [--dry-run] |
add --json <file|-> | extract --raw <id> [--write]`. Logs `<state dir>/deals/kb.log` (operations) / `ingest.log` (scheduled job).
