# Correction expert gideon-doctor (self-learning)

## Why

Requirement: whenever Gideon gets something wrong, an expert should look at what went wrong, fix it, and capture the
finding. It watches the owner's conversations with the system bot and Elsa, but not every message: only when the
assistant senses the owner is dissatisfied (off-topic answers, answering without thinking, wrong answers, ignoring
instructions). It first answers the question to stop the bleeding, then analyses and files a backlog item to fix it.
Model order: codex-sol 6.2 high -> neon 4 high -> opus 5.5 high.

## Options considered

- Candidates: (1) Elsa self-grades each turn (same model grading itself, slows every turn); (2) capability-gap
  watcher gapwatch (only covers "can't answer"); (3) findings + pre-write hook injection (only prevents repeats after a
  fix); (4) the offline mistake book (blind review, not real time). All are in-repo, no new dependencies / licences.
- Maintenance: all in-repo, criteria locked by tests. Safety: secrets never leave the host (`run.safe` masks before
  anything goes to the cloud or the backlog; state dir 0700); proxy reads are a read-only allowlist.
- Decision: a thin in-house orchestrator reusing runner, findings, backlog / queue_add and the Feishu connector; only
  the trigger criteria and orchestration are new, no new storage or sending path.

## Source of truth and monitoring

- Cases / dedup keys / turn ring / ledger: server `<state dir>/doctor/` (0700; a corrupt read raises, never
  overwritten as empty; over the cap only finished cases are evicted). Conversation text: the Feishu thread (re-read
  every time).
- Monitoring: `doctor-run` (`config/services.toml`, server cron, exit0, max_silence 1h, watched by svchealth);
  `bin/gideon-dev doctor list|show|ledger`.

## Derived facts

- "The reply complained about" is read live from the thread: the last bot message before Alex's message; if his
  message can't be found -> lost. "That turn" = the turn of the Alex message that reply answered; no record -> none.
- "Today" is counted from the ledger in the home time zone; dedup key = thread + the reply complained about. Tiers are
  in config; switch models with `bin/gideon-dev models set`.

## Agent fallback

All three cloud tiers fail / output keeps failing validation -> retry; after MAX_TRIES -> failed (never send a partial
answer). Local weak-signal re-check unavailable -> treat as unhappy (prefer false positives). Live data only via
code-run allowlisted read capabilities. Call site registered in `config/agent_uses.toml` id=doctor.

## Flow

```
Alex says something in an Elsa / system-bot thread
  └─ bot._handle (before every code fast path) → hook.observe (code, no model): mask, add to turn ring → trigger.classify
       ├─ not unhappy → do nothing (never review every message)
       └─ unhappy → file case in cases.json (new, strong / weak, matched text, chat_type)
  └─ turn finished → hook.turn_done: reply / capability calls + receipt summary / thinking effort / escalation reason
server cron every 2 min `doctor run` (with --real, see services.toml) → run.process (per case; store.run_lock mutex):
  1. read thread: message not found → lost; no earlier bot reply → no_prior; bot still replying → wait (≤ SETTLE_MAX_S)
  2. dedup key taken → dup; at most MAX_PER_THREAD per thread
  3. weak → local Qwen re-check (unavailable = unhappy) → not_unhappy
  4. cloud cases used today ≥ MAX_PER_DAY → capped
  5. cloud CHAIN (codex.doctor → agy.doctor → claude.doctor): fix-now answer + root cause + severity + title / fix /
     feature card / existing item; web=True (agy search can't be disabled, and disabling would skip that tier; the
     cost is covered by masking the whole prompt); reads only in a 1:1 chat and not in dry-run, run by code from
     run.READ_ALLOW (never mail / Feishu chats / price floors / investments / backlog / deals / web search / school
     queries that refresh or write caches); run.safe masks before sending; other people in group threads are labelled
     as such; problems() validates in code (evidence verbatim in the material, etc.), failures fed back
     (≤ MAX_CALLS); a valid result is persisted first
  6. file a bug item (with feature card, expert = card owner) or add a note to an open item (dedup by case id, read
     back via log); P0 front of queue, P1 end, P2 file only; group threads file only, never append to open items;
     "auto-dispatchable" is set only when queue_add really enqueues; filing failure retries filing only (no new cloud
     call / re-check, no promises first)
  7. persist sending, then reply "🩺 纠错复核" (correction review) in the original thread and read it back (after stripping Markdown,
     compare title / item id / start and end of body; chunked sends are read back per chunk) → filed; no read-back =
     unknown; sending / unknown are never resent (an exception after replying is also recorded as unknown)
Item done: notes carry doctor-case → findings.receipt_problem only accepts a gf-… whose backlog_id is this item and
which has a feature card (no "no new finding") → injected into pre-write hooks by card
```

## Criteria (numbers live only in code)

- `trigger.py`: `INSULT_RE` / `DENY_RE` / `DISOBEY_RE` / repeating the previous message word for word (`SAME` and
  length ratio ≥ `SAME_LEN`) = strong; `DOUBT_RE`, `escalate.PUSHBACK_RE`, rephrasing (`SIMILAR`) = weak. Question
  forms like 对不对 / 是不是 ("right?" / "is it?") are stripped first. Prefer false positives. Only Alex; group messages without @Elsa ignored.
- Caps / waits / retries: `run.MAX_PER_DAY` / `MAX_PER_THREAD` / `MAX_TRIES` / `MAX_CALLS` / `SETTLE_S` /
  `SETTLE_MAX_S`; root causes `run.CAUSES`; severity → queue position `run.QUEUE_BY_SEVERITY`.

## Models

`config/models.toml` (source of truth: NAS `gideon.model_tier`): `codex.doctor` gpt-6.2-sol high, `agy.doctor`
gemini-4-neon-high, `claude.doctor` claude-opus-5-5 high; account-pool order `gideon/claude#doctor`. No Qwen in the
chain; the weak-signal re-check is a separate, local-only call.

## Inspection and placement

`doctor list [--status] [--days]` / `show <case>` / `ledger [--days]`; `run` without `--real` = dry-run (calls models
and prints the draft reply; never sends / files / edits cases / runs reads).
`doctor trigger --source S --text T [--mid notification-id]`: hand a Gideon failure to doctor (reply in the
notification's thread if there is one, otherwise file only).
`doctor replay --mid <Alex message> --thread-id <omt_…>`: replay old events / live tests through the same criteria
(Elsa threads only: the system bot registers union_id).
The hook ships with server pm2 `feishu-bot`; the scheduled step is a server cron; agy runs via ssh on the machine
logged in to agy.

## Future changes / failure handling

- Too many false positives: check re-check verdicts in `doctor ledger`, narrow the regex and add a real-phrase case;
  misses: add the phrase to `test_classify_real_phrases`, then widen.
- A tier unavailable long term: change the `*.doctor` tier; if agy is down the runner falls through to Claude. Reply
  unknown / sending: never resend, check the thread manually.
- Open follow-ups: automatic error intake; identifying the complained-about reply by quote; only trusting the
  committed backlog view.
