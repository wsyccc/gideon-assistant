# Gideon mistakebook: redacted collector for 6 error signals

Continuously accumulates redacted, high-quality conversation trajectories (target: 300–600 samples over 2–4 weeks) for a later PEFT LoRA run on a Colab A100 80GB against `Qwen4-35B-A3B` (attention `q/k/v/o_proj` only, `bias=none`, standard LoRA, aligned with `oMLX 0.8.5 lora_adapters.py`).

## Existing options considered

- **Candidates**: (1) external observability platforms such as Langfuse / Phoenix / Arize (MIT / Apache-2.0, but they need a resident database + web service and by default store raw prompts in full — a family-privacy and credential-leak risk, heavy to run); (2) full OpenAI proxy logging with batch cleanup afterwards (noisy disk and I/O, and plaintext secrets hit disk before cleanup); (3) an on-demand side channel next to Gideon's existing unified model chain, gateway and Feishu bot exits that masks locally before writing and appends redacted JSONL (reusing the existing `high.scrub_for_cloud` + `idle.scrub` privacy rules).
- **Maintenance**: option (3) adds a single module, `src/gideon/agents/mistakebook.py` (stdlib + existing internal modules): no external service, no new dependency.
- **License**: no new third-party dependency; all code lives in this repo, and the output is standard JSONL compatible with `oMLX` / PEFT.
- **Security**: zero disk writes when no signal fires. On a hit, multi-layer local masking runs before writing (credential labels, fenced secret blocks, Cookie, PEM, JWT, API keys, open_id/union_id, email, North American and Chinese phone numbers, Chinese / English street addresses and postcodes, real names from `config/actors.toml`, addresses from `config/idle.toml`, card and account numbers), followed by a `leak_categories` re-check (anything still suspicious becomes `<REDACTED_FALLBACK>`). Directory 0700, file 0600.
- Decision: build it — a lightweight side-channel redacting collector reusing the repo's masking modules; no resident external dependency, zero cost in normal operation, and plaintext secrets never reach disk.

## Source of truth and routine checks

- Single source for redacted samples: `~/.local/state/gideon/mistakebook/samples.jsonl` (registered in `config/records.toml` as `kind = "record"`, shipped to the NAS by `logship` and kept for 2 years); offline blind-audit dedupe watermark: `~/.local/state/gideon/mistakebook/audited.json`.
- 6 automatic error signals (closed vocabulary `mistakebook.AUTO_ERROR_SIGNALS`):
  1. `exit_gate_cloud_pass`: a code exit gate rejected the answer, then a cloud tier passed (`runner` Qwen `invalid_output` → cloud passes; `feishu_bot` `deepanswer` / `mail_accept` / `deals` / `plainout` rewrites pass the gate);
  2. `owner_pushback`: Alex naturally pushes back or corrects (`escalate.py` `PUSHBACK_RE` / `repeat` / `after-gap`);
  3. `high_revise_approved`: a `high.jsonl` draft was rejected (`concerns`) and approved after revision;
  4. `draft_edited`: a write-operation draft was rewritten (`gmail.send_reply` / `school.klasso_reply`);
  5. `background_degraded`: an unattended background task errored / was truncated / fell back to cloud (`priority="background"`);
  6. `tool_loop_stalled`: multi-round tool looping (`>= 5` rounds, or `deadline` / `max_rounds` fallback).
- Positive samples against forgetting: clean Qwen4 answers are sampled at `15%–20%` (default `18%`, deterministic hash buckets) as `positive_sample`.
- Feishu quick flag: Alex sends "标错 ..." (flag wrong), "/错题 ..." or "记错题 ..." (log a mistake) in a thread; it is stored directly as `feishu_flag` with zero model cost.
- Routine checks: `bin/gideon-dev mistakebook stats` shows counts and distribution; run `bin/gideon-dev mistakebook audit --count 12 --days 7` weekly to spot-check 10–15 production Qwen4 answers.

## Facts that change, and how they are derived

- The real-name and address blocklists are not hard-coded: `config/actors.toml` (names, non-kinship aliases, email prefixes, `[[account]].names`) and `config/idle.toml` (`deal_pickup` / `pickup_address`) are re-read on file `mtime_ns` change, so new members or a move take effect automatically.
- Blind-audit candidates are sampled deterministically and uniformly by sample `id` hash, skipping ids already in `audited.json`, so cloud quota is never spent twice.

## Agent fallback (offline blind audit)

- The weekly audit goes through `runner.run_agent(..., chain=REVIEW_CHAIN)` (`codex` → `claude`, via the `model_accounts` pool; `claude_effort` / `codex_effort` are permanently capped at `high` by `modeltiers.cap_cloud_effort`), registered in `config/agent_uses.toml` (`mistakebook-audit`).
- Exit check: `verdict ∈ {"ok", "wrong"}`. If every cloud tier fails or the output is invalid, it only counts as `failed`: no fabricated verdict, not marked audited, retried next round.

## What will change / what to do when it breaks

- **Write failure / lock error**: every side-channel entry goes through `safe_record`, which swallows errors so a live conversation or background task is never brought down.
- **New privacy shapes**: add the regex in `mistakebook.py` plus a `leak_categories` re-check, with a redaction-boundary unit test + `mutate` lock.
- **Switches and paths**: `GIDEON_MISTAKEBOOK_OFF=1` stops collection in an emergency, `GIDEON_MISTAKEBOOK_PATH` overrides the path, `GIDEON_MISTAKEBOOK_POSITIVE_RATE` tunes the sampling rate within `[0.15, 0.20]` (all registered in `config/env_registry.toml`).
