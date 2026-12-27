# Deals jargon glossary · flow — resolving unknown terms, Elsa answers jargon, review

> Overview, seed and injection rules: `deals-glossary.md`; code `src/gideon/deals/jargon.py`.

## Unknown term → resolve → write back

1. Queue via `note` (⛔ network; every call site is time-bounded): `unsure` from digest / live-search summaries, the optional `unsure` key
   added to offer extraction / method extraction ("terms I cannot read that the glossary lacks"; check does not validate it); terms Elsa
   is asked about that the table lacks. Only word-like items: the whole item is one term (Chinese ≤6 chars, short ASCII word) / quoted /
   uppercase abbreviations and forms like 5/24; must actually appear in the material, be absent from the table, not queued, not asked
   recently; ≤3 per call, queue ≤200. Number / code / email-like items (`sensitive`: ≥3 digits, mixed alphanumeric codes, anything
   `scrub_for_cloud` would mask) ⛔ queued (they would go verbatim to a web-enabled model); items the consult would split into several
   terms (X/Y) ⛔ queued (one item counting as two overflows the batch cap).
2. Resolve via `resolve`: at the end of each `ingest.py run` round (cron every 30 min, `deals-kb-ingest`) using the round's leftover time;
   below `RESOLVE_MIN_S` skip, at most `RESOLVE_MAX_S`. Take ≤ `RESOLVE_BATCH` terms, **one `consult.Session` call per term** (table
   lookup → Codex → agy → Claude, read-only with web); one term per call keeps sources attributable. Terms not reached
   in time go back unchanged, no try counted. The question carries only the term and a fixed context (`ASK`: credit cards /
   deal-hunting community …), ⛔ raw text (sources include private groups), so the call site passes `consult_web=True`. Write-back criteria
   live in consult: confident, the answered term matches, meaning valid, sources http(s) only → `Glossary.learn` (auto, learned_by,
   learned_for = deals-jargon); here sources are additionally required (`_NeedSources`; consult itself allows none).
3. No repeat lookups: while holding the lock, the batch is marked `asking`, then the lock is released for the calls (Elsa's queueing never
   blocks); afterwards each term is recorded in `asked.json`: learned → learned; explicitly unsure → answered; missing / invalid / no source /
   backend failed / process died → failed, stays queued, retried after `RETRY_FAILED_H` hours, gave_up after `MAX_TRIES`. learned /
   answered / gave_up are closed: not re-asked for `ASK_AGAIN_DAYS`, removed from the queue.
   Injected auto entries carry only a short meaning (no aliases / context); the block is fenced in `<<<黑话表 … 黑话表完>>>` (jargon table … end), labeled as
   data, fence markers stripped from entries (so web text cannot persist as instructions in later prompts).
4. Accounting: every consult still writes one line to `<state dir>/agents/consult.jsonl` (task = deals-jargon); ingest logs
   `jargon=<outcome>:[terms…]`.

## Elsa jargon questions

- When `deals.search` has a query and no node / offer / method, it first detects jargon questions (`jargon.question`: the whole sentence
  asks, e.g. 「DP 是什么意思」「什么是三吃」「NLL 和 PUJ 啥意思」「what does YMMV mean」 (all "what does X mean"); half-sentences with another question do not count).
  At least one term in the table, or an explicit ask for a meaning / abbreviation with all asked items word-like → `qtype = jargon`,
  `answer` composed by code (meaning, context / example, source; auto entries flagged pending review, missing terms stated and queued),
  ⛔ DB query, ⛔ live search, ⛔ network. The answer itself is the three-part plain-language format + one 「细节:出处」 ("details: source")
  line (conclusion ≤80 chars; the slash in "5/24" becomes full-width, ⛔ otherwise it is taken for a path and the rewrite mangles or cuts
  the source; tests check every seed term). Connectors 和 / 与 / 跟 ("and") without spaces, as in 「DP和NLL」, also split.
  The output gate requires Elsa's answer to be this three-part or a Q&A format (`jargon.problem` rejects only if both
  `plainout.problem` and `answer_problem` fail; conversation replies leave through the Q&A exit, with no section names): rejected once ("copy it verbatim"), then
  the code answer — ⛔ the plain-language gate's stepwise rewrite.
- Output gate: `gate.is_deals` accepts jargon questions with at least one term in the table (⛔ dragging 「skibidi 是什么意思」 (what does skibidi mean) into the
  deals gate); when `Ctx.jargon_q` is set it runs before the price-comparison branch and checks only against the jargon result covering
  the asked terms (`jargon.problem`: all asked terms mentioned, at least one meaning text present, auto entries flagged pending review,
  missing terms stated within `MISSING_NEAR` chars); not looked up → reject and ask to look up; still failing → fall back to that jargon
  result's code answer, or look up the local table directly. If the original question is an offer question, a jargon lookup the model
  made on the side ⛔ turns it into a jargon question (bypassing offer checks), ⛔ counts as having queried the offer KB, ⛔ serves as fallback.
  When asked terms are not in the table (strict match fails), check against terms in the question, ⛔ trust the tool's terms (asking
  about 粮仓 "granary" but looking up NLL). Missing terms must use phrasing like 表里还没有 / 没收录 / 查不到 ("not in the table yet / not listed /
  not found"); 没有年费 ("no annual fee") does not count. Before queueing, emails / links are stripped; all-caps ≥7 letters count as codes.
- The toolpick deals keywords do not include 什么意思 ("what does … mean"): if Elsa lacks deals.search, the output gate rejects and the
  retry adds the deals tool (`agent.py`).

## Review flow

`bin/gideon-python services/deals_kb/jargonctl.py review` on the host running the extraction pipeline (server) lists auto-learned entries,
each with a TOML snippet ready to paste into `config/deals_glossary.toml` (`confirmed` left empty until a human verifies the meaning);
entries whose term / alias already exists in the seed are flagged. Review = a dev session verifies meaning and source → pastes into the
seed → commits. The seed shadows same-term auto entries; learned.json need not be edited.

## Build vs reuse

- Options: ① the model looks up unknown terms during each analysis; ② consult on the spot; ③ queue and consult in batches.
- Maintenance: in-repo `consult.Session`; no new dependencies.
- Safety: ①② send raw text out and slow time-bounded calls; ③ sends only term + fixed context.
- Decision: ③ in-house — consult's lookup / chain / write-back criteria plus a queue and scheduling.

## Sources of truth and polling

- `glossary/pending.json` / `asked.json` / `learned.json` in the server's state dir; consult ledger `agents/consult.jsonl` (task = deals-jargon). Periodic `jargonctl.py review`.

## Deriving facts that change

- Re-ask timing is computed from `asked.json` times + `ASK_AGAIN_DAYS` / `RETRY_FAILED_H`, ⛔ hard-coded dates; Codex takes ~78 s for 5
  terms, `RESOLVE_MAX_S` is sized for that — re-evaluate when changing models or the consult chain.

## Agent fallback

- All three consult backends fail / time out → the batch is "not asked", stays queued, retried after `RETRY_FAILED_H`; unsure answer →
  not written, recorded as answered. Errors in resolve are only logged, ⛔ break the pipeline (`make_resolver`).

## What will change / when things break

- Queue full (`PENDING_MAX`): oldest dropped; a term that never resolves stays out of the table → add it to the seed manually.
- Process died mid-batch: those terms are `asking`, re-asked after `RETRY_FAILED_H` (⛔ stuck forever).
- Misdetected jargon question → only whole-sentence meaning questions count, the gate needs a table term; add phrasings to `jargon.Q_RES` + tests.
