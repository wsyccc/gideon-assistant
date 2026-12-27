# Structured output: old/new replay and rollout

> Main manual `structured-output.md`. This page holds only replay data and the rollout list (design page cap 8KB).

## Old vs new replay

Tool `bin/gideon-python -m gideon.dev.structured_replay clash|deals` (real runner, spends pool quota, display only, ⛔ no DB
writes / web completion). Success = passes the call site's code check and matches the expectation (samples expecting "can't
tell" must actually parse an empty choice). `calls` = run_agent rounds (re-asks = rounds − 1; a deals extraction's first ask
after switching tiers counts), `model_calls` = actual model calls per tier.

One real run (friday, real runner, all landing on the codex tier; Qwen not deployed, so not compared):

| Call site | Sample | Style | Parsed | Model calls (re-asks) | Total time |
| --- | --- | --- | --- | --- | --- |
| Conflict reply parsing | 8 colloquial replies × 3 = 24 | old `run_agent` | 24/24; correct 21/24 | 24(0) | 110.1s |
| | | new `run_structured` | 24/24; correct 21/24 | 24(0) | 102.8s |
| Deals extraction (first extraction step only, ⛔ no web completion / DB write) | 4 `deals_raw` rows | old | 4/4 | 4(0) | 114.0s |
| | | new | 4/4 | 4(0) | 105.2s |

Reading (only what was actually seen):
- **codex never produced a shape error** (24 + 4 all passed first time), so there is **no discernible difference in success
  rate, call count or time** (time differences are noise). The re-ask path was **never triggered** on a real model; its
  behaviour is locked only by unit tests (`tests/test_structured.py`, fake model feeding wrong types / values / missing keys).
- The 3 "wrong" conflict replies are one sentence (stop from next Monday, resume date undecided), wrong both old and new: a
  **semantic** ambiguity of relative dates when today is Sunday, unrelated to structure; pydantic can't help and
  `check_reply` passes it (dates valid).
- One deals row gave 0 offers new vs 1 old: two extractions of the same group message differed (model nondeterminism, `ok`
  true both times), not a validation rejection.
- Conclusion: on a strong model (codex) switching the two sites costs **nothing and regresses nothing**; the value is only on a
  weak model (Qwen, first tier) and on format drift; compare again with the same tool once Qwen is live
  (`structured_replay clash --repeat N`).

## Rolling out further

Background: `src/` + `services/` contain 383 `json.loads`, **most not parsing model answers** (HTTP responses, config, state
files, queue rows…). Model answers have one entry: `run_agent(expect="json")` → `base.extract_json` → call sites take
`res.data`; `agentuse.call_sites()` finds **52 call-site files** (including marker / text), about 38 with `expect="json"`;
those files call `json.loads` themselves about 45 times (mostly reading their own files back). So rollout = **switching these
~38 call sites one by one to `run_structured`**, not editing a hundred-odd `json.loads`. Ordered by risk (the heavier the
write driven by model output, the earlier):

1. **Calendar writes / messages to family / money** (errors hit real life): `course_change/extract.py`, `convo_cal/replace.py`
   + `watch.py`, `gmail_watch/caldiff.py` + `watch.py`, `mycity/watch.py`, `klasso_watch/watch.py`, `exs_watch/watch.py`
   (school notice → reminder), `invest/extract.py`, `photo_backup/core.py` (health records).
2. **Selling / speaking outward**: `idle/sell.py`, `draft.py`, `revise.py`, `research.py` (Marketplace prices, copy),
   `feishu_bot/mailreply.py`, `gapwatch.py`, `deepanswer.py`.
3. **Backlog / knowledge base writes (with code checks behind)**: `dev/intake.py` (splitting), `deals/mextract.py`,
   `nodepage.py`, `deals_kb/buy.py` + `flow.py` + `live.py`, `doctor/run.py`, `connectors/school_follow.py` +
   `school_know.py` + `musepopup.py`.
4. **Read-only judgement / summaries** (errors only mean worse answers): `agents/consult.py`, `high.py`, `mistakebook.py`,
   `dev/review.py`, `coord/analyze.py`, `sessions/distill.py`, `home_network_monitor/triage.py`, `feishu_bot/sysagent.py` +
   `elsainv.py`.

Method: one sub-item per call site (domain code belongs to domain experts), doing three things — ① write a pydantic model
(absorbing current `required_keys` + hand-written type checks); ② keep the existing `check_*` as the `check=` semantic check;
③ prove with a replay test (`structured_replay` sample approach) it is no worse.
`run_agent` stays for marker / text / tool tiers (no "structure" to validate).
