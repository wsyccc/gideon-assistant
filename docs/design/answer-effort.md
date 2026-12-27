# Exhaust sources before answering: Elsa may not say "not sure / ask the school" without checking

**Motivation**: a parent asked Elsa in the school group whether a special costume was required tomorrow. Elsa got the date wrong ("today is Hero Day" when it was tomorrow) and said it hadn't confirmed whether the costume was mandatory and to check with the school.
A single `school.klasso_search query=Hero Day` found the teacher's Klasso post within a minute: "This Friday … is Hero Day! Students are invited to dress as …" -> encouraged, not mandatory.
Requirement: both Elsa and the Gideon system bot must try everything, with reasoning, to answer -- never "I don't know".

## What code does (not left to the prompt)

1. **Detect unsure**: `gateway/exhaust.is_unsure` -- the reply contains "not sure / unclear / haven't confirmed / can't confirm / don't know / check with the school (teacher) / per the school's notice / suggest confirming" phrasing, or asks the asker for materials (`ASK_RE`: "please send me… / please provide / send me the original"; an escalation-tier answer asking for materials also fails). The system bot uses the same check; see `sysbot-agent.md`.
2. **Detect incomplete search**: `exhaust.missing(question, this turn's tool calls, school=…, pre_covered=…)`:
   - School questions (`srcprio.is_school_question`, or a group bound to the school domain): Klasso (`school.klasso_search`) / EXS portal (`school.exs_search`) / school content cache (`school.cache_search`) / family calendar (`calendar.events`) must each have actually been called (calls rejected for invalid args don't count; a prefetched cache hit counts);
   - For a Chinese question, search keywords must include the English original (school content is mostly English), and at least two phrasings must be tried;
   - Non-school questions: at least one source registered for the domain (Tesla / resale / network / investments…) must have been called; with an unrecognized domain, at least one tool (see `answer-effort-domains.md`).
3. **Bounce**: `agent.handle(exhaust={question, school, pre})` detects "unsure + incomplete" at the reply exit (before the source-priority gate) -> bounces, naming the missing tools and suggesting English keywords (`exhaust.KEYWORDS` maps common Chinese words -> English, plus English words already in the question), and demands a reasoned answer (quote + source + date; invited / encouraged / optional = voluntary, must / required = mandatory). Missing tools are added to the tool list (toolpick may not have picked them). At most `MAX_RETRIES = 2` times.
4. **Dates**: the system prompt carries a code-computed "yesterday / today / tomorrow / day after = date, weekday" table (`exhaust.date_line`, household time zone); the model never converts dates itself.
5. **Escalate**: still unsure after bounces (including the source-priority gate's "unsure, checking" fallback) -> `Reply.unsure = True` -> the bot calls `feishu_bot/deepanswer.escalate`: via the runner, Codex -> Claude (`tools="none"`):
   - When the model needs live data it writes `reads`; **code** runs them via the executor (enabled read capabilities minus `deepanswer.DENY`; at most `MAX_READS`; identity still enforced by the executor) and asks the model again with the results;
   - Output validation `parse`: answer non-empty; each evidence quote must actually appear in content read this turn (Qwen tool results + delegated reads) -- unverifiable ones are dropped; sure=true needs at least one verified quote; when unsure a `best_guess` is required (otherwise it's another "not sure" and the next tier is tried);
   - Quotes are verified per **item** (`items_of`: each entry of `results` / `events` / `items` lists, minus url / fetch notes): only **successful** reads count (Qwen tool receipts + delegated results), never request args / error text / no-hit messages (otherwise the model could quote its own query). Source name (Klasso / EXS portal / school cache / family calendar / web) and date come from **the matched item**, never from the model;
   - In round 1 each search source gets a slot first (the model's request if given, otherwise filled by code); remaining slots go to the model's other requests, so a full request list never drops a source;
   - If the parent challenged the cache (`cache_bypass` this turn) -> the escalation tier does not run `school.cache_search`, and cache results are excluded from the verification corpus. School answers from escalation go through `srcprio.check_reply` again, and only quotes verified against Klasso / EXS / school-cache items count as "high-priority evidence" (calendar / web don't); if the evidence includes school cache, the thread records the cache;
   - The reply is assembled by code: answer -> "Basis: source date "quote"" -> when unsure, "Not found: …" and "Most likely: …".
6. **Fallback**: both tiers fail / the runner fails entirely -> Qwen's original reply + a code-written "I checked: Klasso "Hero Day", EXS portal "dress up"…" (`exhaust.searched_summary`); never a bare "not sure".

Email reply drafting, pending write confirmations and system-bot threads skip escalation (system threads already answer via a Codex -> Claude investigation).

## Continued

- Gmail notification-thread follow-ups: `answer-effort-mail.md`.
- Non-school domains, all notification-thread fields, escalation runs all read-only capabilities: `answer-effort-domains.md`.
- Capability usage cards: not knowing what a capability can return or how to fill its args also causes "not sure". Every enabled capability has a runtime usage card; the catalog lists all capabilities + one line;
  code injects the card + related knowledge when preselected / before first call; the escalation tier (Codex / Claude) gets all cards; Elsa has a knowledge-search tool. See `usage-cards.md`.

## Boundaries / known gaps

- Incoming Gmail and pushed notification cards have no searchable read capability yet (`gmail.read_thread` reads only by Message-ID / sender); when the thread root is a Gmail notification, the original email is read as above, otherwise only thread context is used. A search capability is planned separately.
- "Unsure" detection is keyword-based; normal uses of "unclear" (e.g. "the photo is unclear") also match -- with sources exhausted this won't bounce, it only adds one escalation.
- Escalation costs a few minutes; it only runs after two failed bounces.

## Off-the-shelf options considered

Prompt-only "search more" (proved unreliable); a generic reflection framework (LangChain reflection, DSPy assertions; MIT / Apache, but a whole framework that can't express "which sources a family question requires" or "was this quote really read"); hand-written pure-function checks. Decision: hand-written, in-repo, tested with srcprio / toolpick. No new third party; escalation still uses the runner + `scrub_for_cloud`, and delegated reads are read-only via the executor.

## Source of truth

School truth is Klasso / the EXS portal (`school_content` is a copy). Which sources must be checked lives only in `config/answer_sources.toml` (school domain; read by `exhaust.SCHOOL_SOURCES`); the keyword table is `exhaust.KEYWORDS`. When adding a school source (new school platform, Gmail search capability), add a line to that domain's `sources` plus a test.

## Facts that change

"Today / tomorrow" come from the current time the bot injects; `exhaust.date_line` builds the table in the household time zone for the system and escalation prompts. "Mandatory or not" is reasoned by the model from the quoted wording; code only checks the quote was actually read.

## Agent fallback

Meaning of a quote (is "invited" mandatory?) is left to the model; code checks only exhaustion, quote provenance and a most-likely answer. Call site: `elsa-deep-answer` in `config/agent_uses.toml`.

## Failure modes

False bounces -> tighten `UNSURE_RE`; missed bounces (new phrasing) -> extend `UNSURE_RE` + test; escalation often failing -> check `elsa-deep-answer` in the runner log (usually paraphrased quotes).
