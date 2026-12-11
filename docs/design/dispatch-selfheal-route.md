# Routing self-heal blockers: repair session / awaiting live test / one-sentence cards

Split from `dispatch-selfheal.md` (page limit). Code: `selfheal.decide` / `human_text` / `live_text` / `live_ask`, `dispatch._heal` / `_run_fix` / `default_fixer`, `fixsession.fix(intro=)`.

## Why

- A main-session task ("do the 5-step switch") was pushed to the owner as HUMAN, though a session could have done it.
- Live code awaiting one real charging session was reported as "stuck".
- The card's "stuck at" (`_plain(raw, 160)`) joined clauses and leaked commands and half paths.

## Routing (pure code, ⛔ never the model)

| Class | Criterion | Action |
| --- | --- | --- |
| SESSION | `_SESSION`: "需 / 要 / 交 / 由 主会话 / 修复会话", "主会话执行 / 切换…", or starting with "主会话:" (main session:); and no `_HUMAN_STRONG` hit (login / authorization / payment / public exposure / decisions / tapping on the phone / passwords / vehicle control…). Incidental mentions of autosync etc. don't turn into deploy steps; only the `service_stale` failure goes to deploy | `fix`: `default_fixer` starts a repair session via the runner (`fixsession.fix`, opener replaced with `FIX_INTRO`: handed over by the dispatcher, ⛔ don't reopen / done the item, ⛔ don't change repo code), run synchronously (up to `fixsession.TIMEOUT_S`), holding the dispatcher meanwhile. `fixed` → `HEAL_FIX_PROMPT` dispatches a finishing round (with the conclusion and readback evidence), into the daily summary; `need_alex` → push the owner, "what you need to do" = the one thing the repair session named, "who's handling it" = the repair session checked; `need_code` / `unresolved` / no result / crashed → `handoff` (backlog note "handed to the main session: … reopen the item after doing the blocker to redispatch", ⛔ no owner push, not counted as a consecutive queue failure). Same item (identity fixed per item) beyond `MAX_FIX_TRIES` → handoff directly |
| AWAIT_LIVE | `_LIVE`: starting with "等实测:" (awaiting live test:), "真插枪", "真实事件验收", "下次…时看 / 留意 / 对照", "只差…实测"; likewise no hard human asks | `await_live`: ⛔ no "stuck" card. The item stays parked, not counted as a consecutive failure; backlog note "等实测:<one sentence>"; `live_text` is pushed once per item (first line "live, take a look next time you use it"; "what you need to do" = `live_ask`: the sentence after "等实测:" first, else the "下次…时看…" part, with the "需要 Alex" prefix and paths removed, otherwise fixed wording). Owner says it's right → main session marks done; wrong → reopen |

Guardrails added in review: other human asks in the same text (any `_HUMAN` hit, e.g. "需要人工处理", needs manual handling) → no SESSION handoff; awaiting-live is judged per clause (commas split too) and only exempts the "需要 Alex 下次…看" mention inside the awaiting-live segment — other clauses naming the owner / human actions still block; verification failures in `LIVE_BLOCKERS` (dirty tree / not pushed / git failure / stale service / unfixed review; the "not done / missing live test" that blocked items always carry don't count) → no awaiting-live (can't claim "code is live"); markers accept half- and full-width colons; a repair session returning `need_alex` without saying what (parse default "不用你做", nothing for you) → its conclusion becomes "what you need to do".

Also: `verify` returns early for blocked items without checking service versions and review → when the text looks like awaiting-live, `_live_extra` checks them (`service_version_problem` / `review.gate_problem`; unjudgeable = failed), merging failures and reasons into classification: stale services go to DEPLOY (auto restart + readback), unfixed review to REVIEW (keep fixing), ⛔ never "code is live"; hard errors in the same text (`_HARD_FAULT`, full disk…) exclude SESSION / awaiting-live, transient faults exclude awaiting-live; with notifications off nothing is recorded as "reminded".

Unrecognized clauses never pass (`live_unrecognised`): awaiting-live holds only if every other clause is recognized wrap-up boilerplate — split by sentence (`;` / `。` / newline / `(另:`, not inside parentheses); sentences without the awaiting-live marker must start with boilerplate (code live / tests / live test / knowledge / tell me when looked…) and contain no fault words (failed / error / stuck…; "红绿" (red/green) doesn't count); after the hit comes the plain continuation for the owner: no fault words, every comma segment outside parentheses must start with an owner action (look / reply / tell / compare…, or "在…里让"; not single characters mid-segment), and comma segments before it must be recognized; of dispatch's consequences only the verbatim "未 done:排期状态是 blocked,不是 done" passes; a "主会话:" sentence isn't boilerplate. Unrecognized text becomes a cause (HUMAN), not a repair session. Fault words include negations (not yet / not pushed…), but observation questions like "看是否报错" (check for errors) don't count; "需要 / 要" (need) in the continuation not followed by the owner / an action for him = another task, unrecognized. "等实测:…;数据库连接失败" (DB connection failed) → reported as human with the raw text, ⛔ dispatching not stopped. Replays of real texts still judge awaiting-live.

Priority: REVIEW → DEPLOY (only with the `service_stale` failure, or without SESSION / AWAIT_LIVE) → AWAIT_LIVE → SESSION → TRANSIENT → HUMAN. The Cloudflare criteria treat SESSION / AWAIT_LIVE as "other real blockers", so they're never silently backed off as a pure block.

Block text convention (step 5 of the dispatch prompt): things the main session can do are written "主会话:<what to do>", pending real-event acceptance "等实测:<what the owner should check next time>"; the regexes above catch texts that don't follow it.

## Cards (HUMAN / stall / need_alex)

`human_text`: ⛔ never the raw block text. `_plain_parts` makes each clause plain (fixed wording for known blockers; otherwise strip backtick contents, `--flags`, `bin/…`, angle brackets and the `block:` prefix, then `plainout.scrub` removes paths / codenames / hashes); "stuck at" = known blocker → first non-ask clause of ≥ 5 chars → ask clause, one sentence only (`_one`, ≤ 60 chars); if the blocker itself is an ask, "there's a step you need to do (see below)". Plus "who's handling it" (default "nobody is continuing; the item is paused for you"); what the owner must do (`Decision.ask` or the first ask clause, minus the "要 Alex 在" prefix) goes alone into "what you need to do". The raw verification text still only goes to `events.jsonl`.

## Existing-solution evaluation

- Candidates: (1) direct HUMAN push + manual reopen; (2) a model decides; (3) regex routing + the existing repair session.
- Maintenance: (3) adds only regexes and a branch; (2) costs a model call and drifts. License: in-repo code only.
- Security: repair-session guardrails unchanged; hard human asks are still pushed.
- Conclusion: build (3).

## Source of truth and periodic checks

Block text / verification failures (`Outcome.detail`); ledger `heal/ledger.json`; events `heal_fix_*` / `heal_await_live`; `dispatch heal`.

## How changing facts are derived

Nothing derived: classified fresh each time; repair results used only after `fixsession.parse` validates them.

## Agent fallback

Repair session fails / invalid output / crash → handoff to the main session (noted), ⛔ no owner push; registered as `agent_uses.toml fix-session`.

## What will change / what to do on errors

- Later: awaiting-live could auto-read back specific events; for now the owner looks.
- Misjudged SESSION (actually needs the owner): the repair session returns `need_alex` → pushed anyway; misjudged AWAIT_LIVE: the item stays parked with a visible backlog note; the main session can reopen it.
