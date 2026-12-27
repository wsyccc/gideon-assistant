# Gideon mistakebook: redacted collector and the training-ready criterion

Continuously accumulates redacted, high-quality conversation trajectories (target: 300–600 samples over 2–4 weeks) for a later PEFT LoRA run on a Colab A100 80GB against `Qwen4-35B-A3B` (attention `q/k/v/o_proj` only, `bias=none`, standard LoRA, aligned with `oMLX 0.8.5 lora_adapters.py`).

## Off-the-shelf evaluation

- **Candidates**: (1) external observability platforms such as Langfuse / Phoenix / Arize (MIT / Apache-2.0, but they need a resident database + web service and by default store raw prompts in full — a family-privacy and credential-leak risk, heavy to run); (2) full OpenAI proxy logging with batch cleanup afterwards (noisy disk and I/O, and plaintext secrets hit disk before cleanup); (3) an on-demand side channel next to Gideon's existing unified model chain, gateway and Feishu bot exits that masks locally before writing and appends redacted JSONL (reusing the existing `high.scrub_for_cloud` + `idle.scrub` privacy rules).
- **Maintenance**: option (3) adds a single module, `src/gideon/agents/mistakebook.py` (stdlib + existing internal modules): no external service, no new dependency.
- **License**: no new third-party dependency; all code lives in this repo, and the output is standard JSONL compatible with `oMLX` / PEFT.
- **Security**: zero disk writes when no signal fires. On a hit, multi-layer local masking runs before writing (see "Privacy" and `redact_text` for coverage), followed by a `leak_categories` re-check (anything still suspicious becomes `<REDACTED_FALLBACK>`). Directory 0700, file 0600.
- Conclusion: build it — a lightweight side-channel redacting collector reusing the repo's masking modules; no resident external dependency, zero cost in normal operation, and plaintext secrets never reach disk.

## Training-ready criterion (code: `src/gideon/agents/mbquality.py`)

A trainable mistake = **original question + original wrong answer + confirmed correct answer**, all three, where the correct answer differs from the wrong one and follows the current reply rules. Each record lands in exactly one bin
(`classify`): `trainable` / `pending` (the note says what is missing) / `infra` (local model queued or timed out, not counted as wrong) /
`format_only` (only layout or wording changed) / `excluded` / `good` (good example) / `good_unchecked` (good example not spot-checked).

- Correct answers come from four sources only: `owner` (Alex approves, gives the answer in the thread, or confirms sending an edited draft), `doctor` (closes with "the later one already answered correctly"),
  `cloud_review` (cloud review passed), `readback`. A new answer right after a correction is **only a candidate** (recorded only once the reply was really sent, with its message id).
  A late review / doctor pass ⛔ never revives a voided one; one Alex approved himself ⛔ is not withdrawn by a review rejection.
- Excluded: the answer forces the old "结论 / 发生了什么 / 要你做什么" (conclusion / what happened / what you need to do) template onto a chat, writes "你点头我就发" ("say yes and I'll send it"), leaks tool calls, or is truncated;
  doctor finds the root cause is a code / capability bug (not a model mistake).
- Good examples pass a code gate before storing and count only once **spot-checked** (`audit_ok`). If the same thread is corrected later, earlier candidates and good examples are voided.

## Event ledger (original lines are never changed)

`samples.jsonl` is append-only; what happens later is recorded in `events.jsonl` in the same directory (`confirm` / `void` / `reject` / `exclude` / `audit_ok`)
and layered on at read time (`views`). Withdrawal = append an event, ⛔ never delete a sample. The evaluation set reads `confirmed_mistakes()`, ⛔ no second copy.

## How records come in

- Corrections in a thread (`PUSHBACK_RE` etc.): the previous answer is recorded as wrong, with the original question; an approval word ("对了" = "that's right") promotes the adjacent candidate to correct (the message replied to,
  or the last bot message in the thread, must be exactly that one); edited drafts pair by their confirmation card and count as approved only once sent.
  Feishu message ids in meta are not masked (withdrawal and approval pair on them).
- Feishu "标错 …" (flag wrong): the question and wrong answer are taken from the thread; with "正解:…" (correct answer:) it is Alex's correct answer.
- **Main session**: when Alex points out a model mistake, the coordinator records it on the spot (this is in the session-start injection, `hooks.session_context`):
  `bin/gideon-dev mistakebook record --question … --wrong … --why … [--right … --confirmed-by owner] [--message om_… | --thread om_…]`
  (`--message` = take the question / wrong answer from the Feishu thread). Code-rule / capability problems are not model mistakes: file a backlog item, ⛔ not here (`--cause code` is refused).
- Exit-gate rewrites, background degradation, tool loops, blind audit, positive samples (15%–20% by deterministic hash): the existing side channels.

Samples live only on the machine running the Feishu bot (`feishu-bot` in `config/services.toml`); commands typed elsewhere are forwarded over ssh, all parameters via stdin, never in ssh / remote argv (the remote runs the hidden verb `remote`).

## Privacy

Two layers before writing: credentials / email / phone / address (`mistakebook.redact_text`) → third-party placeholders (`mbmask`: `<PERSON_n>` `<IP_n>` (including private IPv6)
`<SCHOOL>` `<CLASS>`; one person keeps one number within a record; two people sharing a surname are not merged). Names are recognized from context, not only `actors.toml`: strong cues (titles, greetings, "X 老师" = teacher X,
sender, surname after a contact role) are kept in the local `names.json` and masked wherever they appear later; weak cues mask only that record; fix false hits with `mistakebook names --ignore`, misses with `--add`.

**The whole set is re-checked before export** (`export`): code re-check + local Qwen name recognition (`chain=("qwen",)`, the home model, ⛔ never cloud); any residue in any record,
or an unavailable local model → nothing is exported; `--out` ⛔ may not point at the mistakebook's own files. `audit` runs the same recognition before sending any sample to the cloud and sends nothing it cannot check. Export takes every trainable record; good examples are at most 20%.

## Commands

`mistakebook stats` (count per bin) / `reclassify [--apply]` (view only by default; `--apply` first backs up both files to `backup/<time>/`,
then re-masks, replays the correction chain and merges doctor closures; ids unchanged) / `confirm <id>` / `exclude <id> --reason` / `export` / `names` / `audit`.

## Third-party masking options

- Candidates: (1) Microsoft Presidio (MIT); (2) a fixed name list; (3) context regexes + local-model re-check.
- Trade-off: Presidio needs spaCy models, recognizes Chinese names poorly and by default treats merchant names as entities; a fixed list misses new teachers and contacts.
  Decision: (3), no new dependency, samples never go to the cloud.

## Source of truth and routine checks

- Single source: `~/.local/state/gideon/mistakebook/` (`samples.jsonl` + `events.jsonl`, registered in `config/records.toml`,
  shipped to the NAS by `logship` and kept for 2 years); the name table, backups and exports stay local (exports can be regenerated); blind-audit watermark `audited.json` (missing = never spot-checked).
- Routine checks: the trainable count in `mistakebook stats`; `mistakebook audit --count 12 --days 7` reviews candidates and spot-checks good examples
  (on a weekly schedule).

## Facts that change, and how they are derived

- Family names and addresses are read from `config/actors.toml` and `config/idle.toml` on file `mtime_ns` change; third-party names are learned from sample context.
- Bins are not stored: they are recomputed from samples + events under the current criterion, so existing records follow criterion changes.
- Blind-audit candidates are sampled uniformly by sample `id` hash, skipping ids in `audited.json`.

## Agent fallback (offline blind audit)

- The weekly audit goes through `runner.run_agent(..., chain=REVIEW_CHAIN)` (`codex` → `claude`, via the `model_accounts` pool; `claude_effort` / `codex_effort` are permanently capped at `high` by `modeltiers.cap_cloud_effort`), registered in `config/agent_uses.toml` (`mistakebook-audit`).
- Exit check: `verdict ∈ {"ok", "wrong"}`. If every cloud tier fails or the output is invalid, it only counts as `failed`: no fabricated verdict, not marked audited, retried next round.
- Name recognition uses local Qwen (`mistakebook-ner`); if it cannot run, export is refused and that record is not sent to the cloud. The mistakebook's own model calls are not collected.
- The same `audit` run first reviews candidate answers awaiting confirmation: pass → `confirm` (cloud_review), wrong → `reject`.

## What will change / what to do when it breaks

- **Write failure / lock error**: every side-channel entry goes through `safe_record`, which swallows errors so a live conversation or background task is never brought down.
- **New privacy shapes**: add the regex and re-check in `mistakebook.py` / `mbmask.py`, with a redaction-boundary unit test + `mutate` lock.
- **Switches and paths**: `GIDEON_MISTAKEBOOK_OFF=1` stops collection in an emergency, `GIDEON_MISTAKEBOOK_PATH` overrides the path, `GIDEON_MISTAKEBOOK_POSITIVE_RATE` tunes the sampling rate within `[0.15, 0.20]` (all registered in `config/env_registry.toml`).
