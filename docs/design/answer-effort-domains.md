# Exhaust before answering, continued: beyond school, Elsa uses every resource

> Continued from `answer-effort.md` (8KB one-page limit). Email example: `answer-effort-mail.md`.

**Motivation**: the requirement is not just email -- Elsa should exhaust every means to answer anything, and the agent should consult the index of the capabilities it needs.
Code review found: the exhaustion check only understood school (Klasso / EXS / cache / calendar), so any other question passed after "some tool was called"; toolpick keywords missed "which card was charged" or "where is the car parked"; the escalation tier could only run `school.*` / `calendar.events` / `web.search`; and in notification threads only title / category / body of notify_ctx entered the prompt.

## What code does

1. **Register required sources per domain**: `config/answer_sources.toml` (not hard-coded). Each domain has `keywords` (must match the question; narrower than toolpick: match = must check), `categories` (notification category of the thread root), `need` (all = every source, school; any = at least one), `english` (school: English original + ≥2 phrasings), `sources` (key / plain name / capability). The school domain has no keywords; it relies on the bot's school detection or school notifications. Registered capabilities must be enabled read-only capabilities (`test_registered_sources_are_enabled_read_capabilities`).
2. **Detect incomplete search**: `exhaust.domains_for(question, school=, category=)` resolves domains -> `missing` lists gaps per domain, e.g. "resale item data (idle__list, check before answering)"; calling only unrelated tools (e.g. web search) doesn't count. Non-school domains count only successful reads (a failed read still bounces; for school, success or failure both count as tried). No domain recognized = old rule (at least one tool called). When the owner has a file-reading tool, reading the **matching** file also counts: one in the domain's `files`, or (for domains resolved from the notification category) the notification's evidence files; other allowlisted files don't.
3. **Bounce names tools**: `retry_text` uses `REASONING_ANY` for non-school domains (quote the text / values the tool read + source + time; never ask the parent for materials); `tools_to_add` extracts tool names from the gap text and adds them to the tool list.
4. **toolpick keywords** (`config/toolpick.toml`): the Tesla domain includes `ha.find_entities` / `ha.entity_state` (Tesla data lives in HA entities `sensor.tesla_*` / `binary_sensor.tesla_located_*`); investments became their own domain; Gmail gained charge / bill words; network gained device / IP words.
5. **Thread root is a notification** (bot): `elsa_ctx_block` carries **all** notify_ctx fields (title / category / source expert / service / push time / evidence / evidence files / sending bot / body / original email; new fields without a registered plain name go in under their raw key); `EXH.category_caps(category)` preselects all of that domain's sources into `extra_tools` (even without keywords in the question); if the asker is the owner and the notification registered evidence files -> also `read_evidence_file` (only that one -- no dev commands / network probes; `agent.handle` filters tool specs by the passed read_tools); the exhaustion check gets `category`.
6. **Escalation runs all read-only capabilities**: `deepanswer.read_caps` = all enabled read-only capabilities minus `DENY` (`gmail.read_thread` is pinned to the one email; `feishu.recent_threads` would send family DMs to the cloud; `idle.floor_check` / `idle.scrub_text` are Muse-only; `calendar.audit_timezone` is an audit). Identity is still enforced by the executor (Sam can't read owner-only capabilities). Round 1 always runs the question's domain sources (`exhaust.seed_caps`: a query param gets keywords, no params gets {}, capabilities with required params code can't fill such as `entity_id` are skipped; multi-domain seeds are capped at `MAX_READS` per round); no domain recognized = no seeds (never search Klasso with the question). The prompt's "what to check" also varies by domain (school still requires English originals + all three sources).
7. **Quote verification generalized**: non-school results lack a `results` list -> `items_of` treats each entry of every top-level list of dicts (`items` / `summary` / `entities` / `machines` / `alerts`…) as an item, and merges the remaining top-level fields into one item; program echoes / notes (`PROGRAM_FIELDS`: query / params / message / note…) are excluded from the corpus; numbers count as source text; `people` is skipped only in email (as recipients) and counts elsewhere (`ha.presence`, who is home). School / calendar / web / original email still use the old item lists. Evidence source names come from the registered source name (e.g. "HA entity lookup").

## Off-the-shelf options considered

- Candidates: (1) prompt-only "check more for everything"; (2) generic tool routing (LangChain tool retriever / semantic tool selection with embedding scores); (3) generalize the school checks into config (hand-written).
- Maintenance: (2) needs a vector store and embedding model, and scores are unstable on very short questions; (3) lives in-repo, tested with toolpick / exhaust.
- License: (2) mostly MIT, usable.
- Security: nothing new reaches the network; escalation reads still go through the executor, read-only, with `scrub_for_cloud`; sensitive read capabilities are in `DENY`.
- Decision: hand-written (3). (1) proved unreliable twice; for (2), tool picking isn't the bottleneck (list_all is the fallback) -- what was missing is the code rule "should have checked but didn't -> bounce".

## Source of truth and review

Required sources live only in `config/answer_sources.toml`; tool-picking keywords in `config/toolpick.toml`; the escalation deny list in `deepanswer.DENY`. New capability: a read-only capability that can answer family questions -> add a line to that domain's `sources`; new domain -> add `[[domain]]` + one `DOMAIN_CASES` entry in `tests/test_exhaust.py`.

## Facts that change

Domains are resolved by code from question keywords / notification category; "now / today" is still injected by the bot. Where the car is / whether something sold / how much was invested are all read live by tools -- never answered from model memory.

## Agent fallback

Code can't judge "what is this device" or "does this payment count as a recurring investment": the model answers with reasoning; code only checks "was the domain checked", "was the quote really read", "was it pushed back to the parent". The escalation call site is still `elsa-deep-answer` in `config/agent_uses.toml`.

## What will change / failure modes

- False bounces (a domain word in the question that doesn't need lookup, e.g. "sell" in another context) -> narrow that domain's `keywords`; only checked when the reply is "unsure", so confident answers are unaffected.
- Missed bounces (new domain / phrasing) -> add keywords or a domain; for notification roots, add `categories`.
- Escalation quotes often unverifiable -> check whether `PROGRAM_FIELDS` is filtering out real data for that result shape.
- Evidence files are offered by Elsa only to the owner, and only via file reading; whether to offer them to Sam is open.
