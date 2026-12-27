# Deal extraction that searches and reads

> Feature card `deals-extract`; code `src/gideon/deals/extractflow.py` (graph) / `exread.py` (reads WeChat articles / site search pages) / `exsearch.py` (query check + per-source search) /
> `extract.py` (prompts + code checks) / `services/deals_kb/ingest.py` (injects the real page read / search); registry `config/deals_extsearch.toml`;
> tests `tests/test_deals_extractflow.py` / `test_deals_extsearch.py` (replay of archived pages). Previous: `deals-extract.md` (the whole pipeline).

Extraction must **search and read** (one-line group messages mostly came out as "未找到" (not found)), judge jargon by context,
verify contradicting claims, and use real group nicknames.

## Flow (LangGraph: ≥3 steps + branches + fallback)

<!-- flowgraph:deals-extract -->
```mermaid
graph TD
    START --> preread
    extract -.->|failed| END
    extract -.->|need| search
    extract -.->|none| END
    extract -.->|ready| settle
    fill --> settle
    preread --> extract
    search -.->|found| fill
    search -.->|nothing| settle
    settle --> END
```

- `preread`: article links forwarded in groups (`[[reader]]` in `config/deals_extsearch.toml`: WeChat mp.weixin.qq.com, US Card Guide 101, DoC, Frugal Flyer) are read first as material,
  so the first extraction sees the body. **Links are taken from the text before redaction** (`ingest.share_links_of`): `scrub_for_cloud` truncates the 32-char sn / long params, and WeChat articles cannot be read without them.
  Unreadable ones record the reason in `rec.reads` ("unknown error" page = incomplete / expired share params, abnormal environment, deleted, images only…), ⛔ never treated as if the article did not exist.
  After reading, existing records are **looked up again across all material** (`known_fn`: the merchant may appear only in the article; without a re-lookup there is no id and a duplicate record is created); search hits with the same URL as pre-read articles are not numbered again; article source links drop the sharer params (`provenance_url`); if there is only a forwarded link and the article is unreadable → record failed and re-read next round (⛔ not skipped as "no offer").
- `extract`: the original step, with new keys `queries` (per source), `conflicts`, `doubts` (unsure word senses).
- `search`: `exsearch.plan` checks queries (source registered, has the merchant name, country words added by offer region, emails / long numbers removed, dedup, ≤ `max_queries`) → searches by the source's `how`:
  `site` the site's search entry (DoC / Frugal Flyer, WordPress `?s=`, parse title links), `web` web search restricted by `site:` (US card forum / RFD / US Card Guide 101: site search blocked by Cloudflare or 404),
  `official` web search keeping only the merchant's own domain, `mp` web search restricted to WeChat articles. Results **pass code first** (title / summary must mention the merchant; domain in the source registry).
  Without `queries`, the original single `query` is used.
- `fill`: a second model call; **each new piece of material is first judged for whether it is the same thing** (`judged: [{n, same, why, i}]`, i = which offer it is about; missed / duplicate judgements, or citing same = false or an i not including this offer, are rejected),
  only same = true is cited to fill missing fields; `verdicts` rule on contradictions. same = false material goes to `rec.dropped` (with reason).
- `settle`: unresolved contradictions → the disputed field is cleared and the notes state the dispute and each side's words (the record stays "待核实" = to be verified); doubtful words also go in the notes.

## How counterexamples are blocked (each locked by a replay test)

| Counterexample | Defence |
| --- | --- |
| "SB" searched to a wikihow abbreviation dictionary | the model must first expand it from context (sb = Scotiabank); queries lacking the merchant name are dropped; sources restrict domains; results not mentioning the merchant in title / summary are dropped; the model judges same for the rest |
| "Rove" searched to the furniture store Rove Concepts | the official source accepts only the merchant's own domain (`roveconcepts.com` ≠ `rove`); site sources only registered domains; same = false may not be cited |
| A hotel status offer with a WeChat article link and empty pages | `preread` reads the article (full share params + desktop UA, page ~4MB, `max_bytes` registered separately); the reason is always recorded |
| Images in groups | `chat_materials` marks 「〔图片〕」 as 「〔图片:内容没读到…〕」 ("image: content not read"), `rec.unread_images` counts them, the prompt says ⛔ not to treat it as no image; **reading images** (OCR) is a later item |
| Two people stating different rewards, one written as "1%" | `conflicts` must quote two sentences **verbatim from the material**; adopted only when web verification reaches the official site / forum (`verdicts`); else the field is cleared and the dispute written |

## Jargon by context (see `deals-glossary.md`)

- New seeds: SB (ambiguous: Canadian context = Scotiabank, Swagbucks only in US rebate context) / O4A / ENC (= ENC Mobile, ⛔ not elite night credits in a SIM context) / CP565 (IRS ITIN notice) / init (typo for ITIN).
- The injected section (`jargon.HEAD`) tells the model: pick a sense by the group / country / surrounding text; if unsure, write it into `unsure` / `doubts` and flag it, ⛔ no dictionary sense.
- Learning words (`jargon.note` → `resolve`): the queue stores the **original text around each occurrence** (links / emails / long numbers removed, through `scrub_for_cloud`),
  sent as `context` of the scheduled consult (sending the bare word gives only dictionary senses for ambiguous ones); words asked by Elsa have no source text and are sent bare.

## Off-the-shelf evaluation

- Candidates: (1) hosted search aggregators (Tavily / SerpAPI); (2) our own parser per site; (3) `web.search` + `site:`.
- Maintenance: (1) paid hosting; (2) follows site redesigns, only DoC / Frugal Flyer site search (WordPress `?s=`, a 40-line generic title-link parser) is readable without login; (3) the repo connector.
- License: (1) commercial terms + key (⛔ paid); (2)(3) no new dependency, page content is material only and sources link back.
- Security: (1) larger query egress; (2)(3) queries pass code checks first (merchant name, `scrub_for_cloud`).
- Conclusion: build it — registry-driven (`how` = site / web / official / mp) + code query check + model same-thing judgement; ⛔ no new dependency.

## Source of truth and periodic checks

- Offers are decided by the official page / merchant site; forums / group chats / articles are side evidence; unverifiable contradictions → field cleared, "⚠待核实" (to be verified) + the dispute, ⛔ never pick one yourself.
- Every source carries a verification date / reading method (`config/deals_extsearch.toml`); after a site redesign the replay tests go red (fixtures in `tests/fixtures/deals_extsearch/`) → fix the parser or mark blocked.

## Deriving changing facts

- Offer dates, reward amounts and thresholds are read from material and checked by code, ⛔ not hard-coded; validity in the DB is expired daily by `deals-kb-sweep` from the deadline.
- Country words come from the offer region (CA / US), ⛔ never default to the US.

## What may change / failure handling

- A new source (paid group / Xiaohongshu account) = one registry line + a fixture, no graph change; changed WeChat params / UA requirements → the reason from `exread.MP_ERRORS` appears in records, see `ingest.py replay <raw id>`.
- Nothing found / unreadable: record the reason, extraction still stores, missing fields say "未找到"; with `web.search` unavailable (friday has no gateway) web / official / mp sources are skipped with the reason.
- Search / same-thing judgement use a model: failure or invalid → fallback (no filling, store the first result), ⛔ never a silent wrong answer.

## Notes

- No duplicate processing: preread / search happen once inside `ingest.process` for the same message, results land in `deals_raw.result` (re-entry calls no model); replay `ingest.py replay <raw id>` only displays, ⛔ no writes.
- The outer `ingest.process` (a small graph per item) is unchanged; this graph is just the part inside `X.extract`.
- Later: reading images (OCR of posters / screenshots in groups as material, sourced to that message) is a separate item, see progress.md.
