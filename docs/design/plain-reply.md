# Plain-language replies

Requirement: replies follow three fixed sections — "conclusion (one sentence) / what happened / what you need to do" — ≤8 lines, with details (files / commands / ids) on at most one final line. All checks are in code (`services/feishu_bot/plain.py::problem`): all three sections present, one-sentence conclusion, no internal-process words (review / Qwen etc.), no GHSA·PYSEC·paths·function names in the three sections. Exit `sysbot.review_reply` first runs the normal review to settle content, then `plainify`: pass → send; fail → the model rewrites against the checks (runner, registered `sysbot-plain`) up to 2 times; still failing → a fixed plain template (⛔ never paste the raw technical text). Reviewer wording is no longer exposed (one plain line says whether it was reviewed); review check ④: "block it if Alex could not understand it".

## Applied to every output
Checks and rewriting live in `src/gideon/plainout.py` (`services/feishu_bot/plain.py` is a thin shim). Unified exit `plainout.gate(text, title=)`: pass → send; else model rewrite (runner, `sysbot-plain`); still failing → **code template** (conclusion = title, plain section = body with technical identifiers stripped, raw technical text on at most one "details" line). Wired into: `notify.owner_push` bodies (all Bark / Feishu pushes) and `bot.handle_event.say` (model replies from Elsa and the system bot; fixed short phrases and pending-confirmation echoes use `raw=True` and skip the gate). Rule `safety.plain-output`; `tests/test_plainout.py` replays one netsec / dispatch / Klasso message each. Unit tests default to `GIDEON_PLAIN=off`.

Technical identifiers include, besides ids / paths / file names / function names, underscore codenames (e.g. `service_stale`) and 7–40-digit hex hashes (commits / versions; backlog ids `bl-xxxxxxxx` excluded). Push bodies assembled by code are cleaned with `plainout.scrub` first (stuck-dispatch cards use `selfheal.human_text`).

## Never push placeholders; escalate models

Failure mode: a technical netsec push came out as "I haven't figured this out yet / too technical, not posting / ask me again". Root cause: the old `template` stuffed the raw text into the "details" line; the raw text contained "codex" → failed its own check → fell back to `FALLBACK`. Now:

- `FALLBACK` is only an **internal sentinel** of `plainify`; externally everything goes through `gate`, and `template` **never returns it**: ① a caller-supplied `fallback` (plain real content assembled by code) is used if it passes; ② generic assembly (keep "conclusion / what you need to do" sections if the raw text has them; otherwise conclusion = title / first sentence, to-do = the raw "建议:" (suggestion) line or "不用你做" (nothing for you to do), details line also stripped); ③ progressively drop details / shorten until all three sections fit.
- Rewrite escalates models: `default_rewrite()` returns `go(prompt, start)`, starting at tier `start` of the runner's current order (retries in one round slice the same order; friday with gifted API credit has one extra direct-call tier first, `openai-api.md`), recording the answering tier in `go.tier`; if a rewrite still fails, `plainify` retries from the **next tier** (Qwen → Codex → Claude, once each), always feeding the original plus the previous attempt's problems.
- Network audit: `triage.plain_card` assembles "device / event type / count / verdict / action needed" in code, and pushes via `plainout.gate(body, title, fallback=plain_card(...))`.
- System bot `sysbot.review_reply`: if `plainify` fails everywhere → `template("", original answer)`.
- Lock: `tests/test_plain_never_fallback.py` (replays the original technical draft `tests/fixtures/netsec_card_1113.txt`).

## Rewrites may not add or drop facts

Before accepting a rewrite, `plainify` also runs `facts_problem`: all backlog ids in the original must remain, and no new backlog ids / numbers of two or more digits may appear; on failure move to the next tier. Callers may pass `check` (their own fact check, e.g. dispatch-done notices `donenotice.check_for`), also escalating on failure. If the final `gate` output lost backlog ids, `keep_tickets` appends "细节:排期 …" (details: tickets), merged into the to-do line if over the line limit (⛔ never reverting to raw technical text). See `sysbot-one-reply.md`.

## Links kept verbatim
Clickable URLs (`URL_RE`) are not technical identifiers and may appear verbatim in the three sections. Rewrites ⛔ may not add / alter URLs
(`facts_problem` sends it to the next tier); URLs lost by a rewrite or template are re-added verbatim by `keep_links` as a final "链接: …" (links) line; template `_clean` removes URLs entirely (⛔ never leaving a half `https:/`).

## Pending drafts kept verbatim

Failure mode: in a Klasso thread the model's answer contained the full English letter Alex asked for, but after this gate Feishu showed only the summary and the letter was lost (replay `tests/fixtures/elsa_draft_1117.txt`).

Rule: **a reply containing a pending draft shows it verbatim, ⛔ never just a summary**; rewrites may only add, never remove.

- Detection `plainout.drafts` (code): candidate blocks = between paired separators / code fences / `>` quote blocks / a letter from "greeting line (Hi / Dear / Chinese equivalents) … sign-off line (Best / Thanks / — name)"; a block counts if, stripped of whitespace, it has ≥ `DRAFT_MIN` chars and is letter-shaped or the surrounding text has a cue word (Chinese "proposed / draft / reply letter / I'll send / does this work"…, `DRAFT_CUE_RE`). Long sentences (≥30 chars) in Chinese quotes 「…」 outside blocks need a cue word. Cue-less, non-letter separator blocks (system reports) do not count.
- `gate`: with a draft → only the text outside the draft goes to `_gate` (checks / rewrite / template as above; template fallback uses `DRAFT_FALLBACK`); a to-do of "不用你做" becomes "看一下下面的草稿…" ("see the draft below"; `_ask_confirm`), and the draft follows verbatim (one `---` line above and below).
- Exit check: `drafts_problem(orig, out)` checks the draft appears verbatim in the output; `keep_drafts` re-adds anything lost (add-only). `bot.say` runs `keep_drafts(original, output)` once more after `gate`.
- Prompts (Elsa rule 9 in `gateway/agent.system_prompt`, the gideon expert in `config/experts.toml`) require complete, verbatim drafts.
- Narrowing: cue words count only in the sentence right before / after a block (stopping at another block); the letter sign-off is the last one before the next greeting / separator; short messages (≥ `DRAFT_MIN` = 8 chars) + "请确认" (please confirm) also count.
- Locks: `tests/test_plain_drafts.py` (letters, quote blocks, quoted messages, system reports not misdetected), `services/feishu_bot/test_plain_gate.py::test_elsa_draft_reply_keeps_letter_verbatim` (bot end-to-end).

## Dispatch-done notices (`dev/donenotice.py`)

Failure mode: a "done" notice restated the original title scope and claimed verification, while the scope had been narrowed and readback was unknown. Now:
requirement = scope-changing clauses from the notes before done (`SCOPE_RE`; newest to oldest, keeping only the latest exclusive statement `EXCL_RE`), which take precedence over title details; material = full evidence (cached at verification in `_verified_items`);
real-world checks with weak readback (unknown / unreadable / only "call succeeded", with no non-negated first-hand observation) → must say "调用成功,但没人确认听到 / 看到" (call succeeded, nobody confirmed it); `n/a` says "没法实测" (can't test live);
`check_for` blocks claims from the title that were overturned, "verified" claims with weak readback, and treating this item as leftover; failures escalate, and if still failing use the code template `fallback`.

## Q&A format

Elsa's answers do not use the three-section format: `answer_gate` + `# Title` card + expanded when it fits + missing links sent back; see `answer-card.md`. Deals answers and the system bot's conversation replies also go through `answer_gate`; the three sections remain only for pushes / alerts.
