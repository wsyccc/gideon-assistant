# Checking after-school class holidays, and the fallback when the local model fails

## Origin
Alex asked whether the ballet class on the calendar was wrong — no Christmas break? — "check the studio's mail". The local
model read whole threads one by one and overflowed the context in round seven; the fallback gave a tool-less cloud model
only the thread text, dropping all calendar / mail results, and it answered "no access to mail or calendar" and even made
up a mail skill.

## Approach
1. **What to look up is decided by code** (`services/feishu_bot/coursebreak.py`): a named class with registered institution
   mail (ballet / EDC) + a question about holidays / closure (or "check the institution's mail") → first read that class in
   the family calendar over the holiday window; if Alex asks, also read `gmail.course_notices`; conclusion and quoted notice
   sentences go into the prompt. If the model's reply says it can't read mail / calendar, or is asked about Christmas and
   doesn't say "the institution hasn't sent a notice" → replaced by the code conclusion.
2. **Mail listed in one go** (capability `gmail.course_notices`, `src/gideon/connectors/course_notices.py`, server, read-only,
   Alex only): search the last 120 days by institution domain (or scheduling-platform domain + exact sender display name),
   read each body, return only closure / holiday sentences grouped by holiday. If the scan limit is exceeded or some mail
   wasn't fully read, ⛔ never say "there is certainly no notice" and don't count it as complete (the fallback still asks the
   escalation tier). Negations (not closed / classes as usual) don't count. A question naming a date (12月20日, 12/20) or
   "this week / next week / tomorrow" checks those days; for this winter break, winter notices older than 150 days count as
   last year's.
3. **On context overflow, compress and retry once** (`gateway/agent.py`): keep only used / picked tools and meta tools, cut
   each old tool result to 2500 characters.
4. **Still unanswered → fallback graph** (next section), carrying what was looked up and the thread's images (max 4).

## Fallback graph
A graph because three tiers branch and switch. Applies to the generic fallback when the local model raises
`LLMUnavailable` in Elsa chat; system threads, reply-on-behalf, original-mail fact questions and deals questions keep their
own paths.

<!-- flowgraph:downflow -->
```mermaid
graph TD
    START --> pick
    code --> END
    deep -.-> code
    deep -.-> plain
    deep -.->|done| END
    pick -.-> code
    pick -.-> deep
    pick -.-> plain
    plain -.-> code
    plain -.->|done| END
```

- `deep`: escalation tier (`deepanswer.escalate`), the cloud says what to read and code runs it via the executor; only when
  the domain is recognised / tools can be picked / something was looked up this turn. For a holiday question with both
  calendar and mail found and no images → skipped (the escalation tier redid 22 lookups over minutes; the code conclusion
  suffices), straight to `code`.
- `plain`: tool-less cloud with the looked-up material and images; skipped when there is a code conclusion and no images.
- `code`: send the code-verified conclusion; without one, say honestly where it broke, what was and wasn't found; nothing
  looked up = the old wording.
- Any tier saying "can't access mail / calendar" counts as no answer (`fallback.claims_no_access`); the cloud chain moves on.
- In material leaving the host, items on the escalation deny list (private originals, floor prices etc.) keep only the
  capability name. Images come from this message and the asker's earlier ones in the thread.
- When a parent wants to see the portal, skip `plain`; after a doubt about the cache, `deep` doesn't use the cache either.
- Group replies are visible to all: no pre-reading, and the model / escalation tier calling institution mail is refused;
  with quoted mail in the prompt, the cloud skips the engine whose web search can't be turned off.

## Off-the-shelf evaluation
- Candidates: ① Feishu (Lark) mail — family mail is in Gmail, not applicable; ② Home Assistant's IMAP integration — only
  triggers notifications, can't search and classify by institution; ③ repo `gmail.read_thread` / `gmail.search` — whole
  thread bodies are large (the cause of the overflow), but the IMAP connection and decoding are reusable.
- Maintenance: only classification rules are new; institution addresses in `[[course_mail]]` in `config/gmail_watch.toml`.
- License: stdlib and repo code only, no new dependency.
- Security: IMAP readonly + PEEK; Alex only; no model; no new port, credentials still from the secret table.
- Conclusion: build it (on the `connectors/gmail*.py` connection and decoding; nothing lists closure notices per institution).

## Source of truth and periodic checks
Closures follow the institution's mail; the family calendar only says "what is scheduled now"; both are labelled in the
reply, listed side by side when they conflict, ⛔ code never edits the calendar. New institution mail is watched by
`gmail-watch`.

## How changing facts are derived
The holiday window is derived from the name in the question + today's date (`coursebreak.window`, rolls over years), ⛔ no
hard-coded year; "Christmas 12-18 to 1-5" is only the calendar query range, not a closure conclusion.

## Agent fallback
Wording the rules don't recognise: notice sentences and the code conclusion both go into the prompt for the model to judge;
if the local model fails, the fallback graph above. When mail or calendar reading fails, the conclusion names which step.

## What will change / failure handling
- New class / institution: add a `[[course_mail]]` (key = the class key in `config/course_find.toml`, locked by a test).
- Institution changes sending domain: shows as "no mail received", add the domain.
- Unrecognised notice wording: the reply says "no Christmas closure notice" while `mentions_winter` lists sentences
  mentioning Christmas; on a miss, extend `CLOSE_RE` and add a replay.
- Follow-up actions (cancelling calendar entries per the notice) belong to the course-change subgraph.
