# Deals methods KB · distillation / query / output gate

> Main design `deals-methods.md` (catalog, storage, status, build vs reuse); feature card `docs/features/deals-methods.md`.

## Distillation (`mextract`, each `deals-kb-ingest` round after offer extraction)

1. Take `deals_raw` rows not yet method-distilled (extracted-but-not-stored first, then newest). Materials numbered as in offer
   extraction; each passage has conversation time `at` and `own` (the post author's own words, quotes removed). Forum reply times
   "MM-DD HH:MM" take the year of the message's newest post; an OP without its own time takes the earliest post's time (lower bound),
   tagged op; posts with unparseable times / feeds without post times are tagged untimed. op / untimed passages are stored only as
   "mention" (⛔ register feedback on inferred times).
2. Code pre-filter: a topic word (keyword / alias) hit, or method word + channel name → call the model; channel name only (Rogers / Telus
   are retention channels) → skipped (on a real sample this left about one in five raw messages).
3. Model (`make_agent`, `REVIEW_CHAIN` tier by tier, tools=none, registered as `deals-methods` in `agent_uses.toml`): materials + catalog
   + existing methods in related nodes (≤10 per node, whole topic when the topic hits); same method → `same_as`. Returns
   `{"methods": [{node, same_as, title, what, conditions, steps[], risks, gain, regions, src, mentions[], feedback[{n, verdict, quote}]}]}`.
4. Code check (`check`, after stripping NUL / line separators): keys complete, ≤3 methods, node in catalog, same_as in the list and same
   node, every src item a list of existing numbers, every filled field (incl. steps / regions) cited, amounts / dates / URLs in the cited
   passages, fields within storage limits (⛔ truncation at write time), feedback quotes 4–120 chars and **verbatim** in that post author's
   own words (⛔ quotes of others), a works quote must not explicitly say it failed (`NOT_WORKS_RE`), at least one source conversation.
   Only known keys are stored.
5. Store `to_put` → `MethodKB.put`: sources = every mention / feedback passage; field source = first cited link, field time = newest of
   the cited passages; same_as → merge by id, keep the stored title, append steps after the stored ones (`steps_mode = append`, ⛔ one
   "finally also do D" wiping out A, B, C; if appending exceeds 10 steps, steps are left alone this time while feedback in the same write
   still updates status). Fields backed only by the OP / untimed posts get `UNDATED` (very early; fills empty fields only). Progress in
   `deals_method_raw` (extracted → storing unknown → done); UnknownWrite stays unknown ⛔ rerun; DB error / persistent version conflict
   (`WriteConflict`, certainly not written) → back to extracted for the next round; all rejected by the DB → failed / gave_up by tries;
   `process` refuses unknown / done / skipped / gave_up (a manual `extract --write` does not replay either).
6. Time: a whole round (collect + extract + node pages + methods) ≤ `ingest.ROUND_MAX_S`; method distillation uses only what is left
   (≤ `RUN_MAX_S`); below `MIN_ATTEMPT_S` no new model call starts, each call's timeout is capped at the remaining time; an item not
   called because time ran out ⛔ counts as a failure.

## Query (`deals.search`, same capability)

- Routed to the methods KB when: `method=M<id>` (bare number accepted) / node in the method catalog / question `match` = strong; weak
  (method word + channel name) only when the offer catalog cannot place it; offer word + offer catalog placement without a topic keyword
  (「Shoppers 礼品卡现在有什么优惠」 "any Shoppers gift card deals now") → offer KB. Methods KB has nothing in those nodes and the offer
  catalog places it → offer KB as before; methods table missing (migration not run) also falls back; other DB errors are reported honestly.
- Result `lib = "methods"`: `methods[]` active (active / risky, ≤12, `valid_n` is the real count), `methods_inactive[]`, `mnodes[]`,
  `detail` (drill-down: what / conditions / steps / risks / source conversations; the list carries a slim copy). Each method's sources list
  the status-deciding passage first, then newest to oldest. `M.fit` slims to the tool limit (quotes first, then list text / drill-down
  steps; after `_cut`, every amount with its unit must still be in the source text, ⛔ 「$20 万」 "$200k" cut to 「$20」) before composing
  `answer` (`manswer.render`: three parts, ≤8 lines, one line per method with 〔M<id>〕).
- Live search unchanged: questions about "how to do it right now", or no active method → background live search, answer reports progress.

## Output gate (same machinery as the offer KB, `gate.problem`)

- 〔M<id>〕 must be in this query's results; a question naming 〔M3〕 but citing another → reject; one method per line; dates only from the
  KB (conversation, status, first / last mention, source text); amounts only from source text; non-source phrasing over 4 chars rejected
  (method lines also accept the fixed phrases in `manswer.LABELS`).
- Per-line status (`manswer.status_problem`): an active line carries its conversation date; with no works feedback ⛔ "someone said it
  works"; risky lines state the risk and ⛔ claim no risk; review says pending review / may be dead; dead states plainly dead / cut. Dead /
  review lines ⛔ encourage action: the offer `RECOMMEND_RE` + method phrases 「照着做 / 去刷」 ("just follow it / go run spend")
  (`MA.DO_RE`, incl. 「直接刷 / 刷就行」; applied when results contain methods or the methods KB was queried, even if empty); drill-down
  blocks 「是什么:」「①步骤」「来源对话:」 (what / steps / source chats) are KB text or code-composed and are stripped before judging.
- Active / inactive sets are split by `lib` (`gate._ok`); 待复核 ("pending review") counts as an inactive phrase only for methods (⛔ added
  to the shared `INACTIVE_RE`, which would let an expired offer pass by saying it).

## Build vs reuse (for these parts)

- Options: LangChain / instructor structured extraction (distillation); let the model read KB rows and judge status itself (query).
  Maintenance: active, but they bind their own model clients and bypass the runner. License: MIT. Safety: another dependency set and
  egress path.
- Decision: in-house — reuse offer extraction's material numbering and checks (`extract.text_problem`) and the offer KB's output gate;
  full evaluation in `deals-methods.md`.

## Sources of truth / inference / agent fallback / what may change

- Truth: `deals_raw` raw text and per-passage links. Inference: conversation times take the newest post's year, the OP uses the earliest
  post's time as a lower bound. Fallback: both tiers fail → failed, retried next round; Elsa fails → code answer.
- Sources: Zsxq follows the same path once it writes to `deals_raw`. WeChat groups (`meta.chat`) are wired: one message per passage,
  at = send time (exact), own = the sender's own words (a quoted message becomes its own passage at its original send time); forwarded
  content (shares / forwarded chat logs) and broken times are untimed. Hotmail offers (`meta.mail`) behave like a feed OP: one passage,
  at = sent time (untimed if absent); a feedback message of only two or three characters (shorter than QUOTE_MIN) counts whole as the
  quote. A method exceeding `SOURCES_MAX` sources keeps, in order, dead / cut → ban / blacklist → works → mention, newest within each.
- Jargon: prompts include glossary entries for terms in the material (`jargon.block`); optional key `unsure` = unreadable terms not in the
  table, queued (`jargon.note`, ⛔ network on the spot) and resolved at the end of each pipeline round; see `deals-glossary.md`.
