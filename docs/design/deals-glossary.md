# Deals jargon glossary (黑话表, "jargon table") — seed, per-hit injection, resolving unknown terms, Elsa answers jargon

> Feature card `docs/features/deals-glossary.md`; code `src/gideon/deals/jargon.py`, `services/deals_kb/jargonctl.py`;
> seed `config/deals_glossary.toml`; table read/write interface `src/gideon/agents/glossary.py` (gideon-dev, see `agents-consult.md`).

## Why

Deal-hunting (撸毛) content is full of slang (DP, 三吃 "triple dip", 抛 "flip/sell off", clawback, MS, CF, UR, FHR, plat, retention,
降级 "product downgrade", 爬楼 "reading a long thread", 大毛 / 小毛 "big / small deal", 倒手 "resell", AU, SUB, MSR, 5/24, PC…) that agents
misread. Terms seen in WeChat groups, the Zsxq community (星球) and forums all belong in one table. Five requirements: ① table in config
with term / aliases / meaning / context / example / sources / first seen / last confirmed; ② every deals analysis prompt carries the
matched entries (injected per term found, ⛔ the whole table); ③ unknown terms the agent cannot read are resolved via the runner with web
access and written back with sources (auto, pending review), never asked twice; ④ Elsa answers "what does xx mean" directly; ⑤ ≥80 seed
entries with sources.

## Table (two layers, curated wins on lookup)

| Layer | Where | Written by | status |
| --- | --- | --- | --- |
| Seed | `config/deals_glossary.toml` (versioned) | dev sessions (human / agent verified meaning and source) | curated |
| Auto | per-host `<state dir>/glossary/learned.json` | runner consults (local model consult), `jargon.resolve` | auto (pending review) |

- Seed fields: `term` / `aliases` / `meaning` / `context` (US cards / CA cards / Zsxq / WeChat group / RFD / general) / `example` /
  `sources` / `first_seen` / `confirmed`. Fields `agents/glossary.Entry` does not know (example, last confirmed) are read by `jargon.extras`.
- Criteria (locked by `tests/test_deals_glossary.py`): ≥80 entries; each has ≥1 http(s) source; terms and aliases unique after
  normalization; valid dates; passes `glossary.entry_problem`.
- Initial seed (110 entries): built from high-frequency abbreviations / Chinese phrases in the raw deals corpus (heat threads, RFD, WeChat
  blocks) and the Zsxq cache; meanings checked against public definition pages (Frugal Flyer glossary, Doctor of Credit abbreviations,
  a US-card guide's abbreviation list, Prince of Travel, TPG), every page opened. Chinese phrases with no definition page (三吃, 降级,
  史高 "all-time high", 放水 "loosened approvals", 秒转 "instant transfer"…) cite a real thread that uses them. Entries auto-learned during
  consult testing were reviewed and merged into the seed (the seed shadows them in learned.json).
- Terms with no reliable definition page (抛 / 爬楼 / 大毛 / 小毛 / 倒手 / 粮仓 "granary") stay out of the seed and are left to ③.

## Injection (`jargon.block`, ⛔ whole table)

Wired into these prompts, listing only terms present in the material: per-thread digest `deals_watch/digest.prompt`, live-search summary
`deals_kb/answer.prompt` (question + material), offer extraction `extract.prompt` and fill `fill_prompt`, method extraction
`mextract.prompt`. Image reading is not built yet; it will call the same function. Node pages (nodepage) use already-curated entries
as material and get no injection.

Matching (`_Index`, code):
- Pure ASCII terms of ≥4 chars or with symbols (/ & + space): case-insensitive, whole word (no adjacent letters / digits);
- Alphanumeric abbreviations ≤3 chars: only the table spelling and all-caps; lowercase only when **adjacent to Chinese characters**
  (group chats write 「gc不算」 "gc doesn't count", 「nll」; we / mo / pm in English posts do not count); "5 PM" clock times are not PM;
- Terms containing Chinese match as substrings; single Chinese characters are never injected (毛 "deal", 刷 "swipe"); overly common Chinese words are not
  aliases (楼主 "OP", 返现 "cashback", 因人而异 "YMMV" … removed from the seed);
- Ordered by first occurrence, at most `INJECT_MAX` entries, `BLOCK_MAX` chars; table unreadable → no block (⛔ never break the analysis).
The index is cached by the two files' mtimes (Elsa's process is long-lived).

## Disambiguating by context

- Ambiguous terms are written into the seed with all senses (e.g. `sb` = Scotiabank / Swagbucks; `enc` = ENC Mobile, not a tier-night count); injection carries the `HEAD` note on ambiguity:
  pick one sense from group / country / surrounding text; if unsure, say unsure and mark 「存疑」 (doubtful), ⛔ never force a choice.
- The unknown-term queue no longer stores the bare word: `jargon.snippet` takes ~140 chars around the term from the body only (⛔ no group names / speakers / source tags; links / mail addresses / long numbers / referral codes / code blocks removed,
  `scrub_for_cloud` masking, ≤320 chars) and stores it with the pending entry; `jargon.resolve` sends it as the consult `context` and asks for the meaning in that context. `whole=True` questions (the whole sentence) store no snippet.

Queueing unknown terms → scheduled resolve, Elsa jargon questions and the review flow: `deals-glossary-flow.md`.

## Build vs reuse

- Options: ① query online glossaries (Frugal Flyer / DoC / a US-card guide) live as the data source; ② wiki / dictionary APIs;
  ③ maintain our own table + fill gaps via consults.
- Maintenance: ① three sites, different formats, almost no Chinese slang; ② no deals context; ③ this repo.
- License: ①② page content is copyrighted — link as sources only, write meanings ourselves; ③ none.
- Safety: ①② network on every analysis; ③ injection reads a local file, resolving sends only the term.
- Decision: in-house (③) — existing glossaries lack Chinese slang and need network every time; used only as source pages.

## Sources of truth and polling

- Meanings follow the seed (human-verified, `confirmed` dated); auto entries are reference only and answered as "pending review". Source
  pages corroborate definitions.
- Periodically: `jargonctl.py review` (what this host auto-learned), `jargonctl.py pending` (still queued); reviewed entries go into the seed.

## Deriving facts that change

- Card names / rule abbreviations (5/24, 2/90, PUJ) change with bank policy: meanings describe the rule, exact numbers defer to the source
  page; `confirmed` records the last check.
- Injection cap leaves headroom under the Claude tier's single CLI argument limit (`extract.PROMPT_MAX_BYTES`); if material caps change,
  re-evaluate `BLOCK_MAX`.

## Agent fallback

- Terms not in the table: resolved via the runner consult chain (`consult.Session`, Codex → agy → Claude with web); written back (as auto)
  only when confident + sourced; all three fail / unsure → record that it was answered, do not write, Elsa says the table lacks it.
  ⛔ letting a model write entries from memory.

## What will change / when things break

- Seed growth: injection only covers hits, so a bigger table does not grow prompts; an overly common alias matches every post → inspect
  with `jargonctl.py hits --text …` and drop that alias.
- Wrongly learned term: delete it from learned.json, or write the correct one in the seed (seed matches first).
- A term never resolves: check `pending` / `asked.json`; verify manually and add to the seed. Context-dependent terms (MR = Membership
  Rewards points / Mileage Run) list each sense in meaning with "depends on context".
- Follow-ups: runner local consults reading this seed, source-aware batch learning, and image reading — all reuse the same injection.
