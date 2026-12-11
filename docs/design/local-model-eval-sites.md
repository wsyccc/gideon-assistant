# Local model re-evaluation: per call site

> Pages: [overview and measurements](local-model-eval.md) · this page. Registry: `config/agent_uses.toml`; code numbers are authoritative.
> "Default level" = `runner.think_for`: an explicit think at the call site wins; background tool-less = high (BATCH); otherwise medium (WORK).

| Call site | Now: chain · thinking · timeout · limits | Original rationale | Recommendation / done here | Evidence |
| --- | --- | --- | --- | --- |
| gmail-watch | standard chain · medium (explicit) · background 300/600 s · body 12000 · 12 per run | "Qwen reads mail slowly" → 6 msgs / 6000 chars | local; body 12000, 12 per run, explicit medium | p50 28 s per message; a 9671-char newsletter has dates in its second half |
| exs-watch · klasso-watch | standard chain · default (→ high) · background 300/600 s · body 8000 / message 8000 | standard chain | local high; code date check + caps (follow-up) | dates not in source: medium 3/15, high 1/15 |
| klasso-image-text | standard chain · default (→ high) · 900 s · transcript 6000 | Qwen vision first | local, unchanged | readings 38/38 |
| invest-extract · idle-research / draft · session-distill · capability-gap-plan | standard chain · default (→ high) · background 300–600 s | one-shot background jobs | local high (amounts / prices already checked against source by code) | high invents fewer dates on similar jobs |
| convo-cal · high-review drafting | standard chain · xhigh · background 600 / 900 s | reasoning tier / 90 s always timed out | local unchanged; thinking tokens now per level | under Qwen, xhigh at 4000 truncated 16/41 |
| netsec-triage · alex-agent | Pi tool loop · `think or` medium · 900 / 1800 s · 16 steps | multi-step forensics / phone control | local medium unchanged (thinks every step; high multiplies total time) | — |
| photo-backup | standard chain · medium · interactive 90 s (cron did not set background) | — | move to background tier (follow-up) | — |
| sysbot-plain · say-route · intake-split · calendar-fallback · elsa-ask-expert · school-know · idle-revise / sell · elsa-mail-draft · elsainv local tier · agent run | standard chain (or per tier) · medium · interactive 90 s | someone is waiting | local medium unchanged; 90 s is enough | production sysbot-plain on Inkling p50 32 s |
| Elsa chat (listener / bot / agent.handle / escalate) · gideon ask | qwen_first · decide(): off / medium / xhigh · 600 s · context 6000 | owner accepts a 10-minute wait | local medium unchanged; high / cloud drafting pending owner decision | 6-dialogue replay in overview |
| deals-extract / methods / node-page / answer | codex → claude (skip local) · xhigh · 420 / 300 s | hard, needs heavy web lookup | stay in cloud; retest after prerequisites (follow-up) | local passes check 4/7, 3–11 min each |
| dev-review · coord-analyze · fix-session | codex → claude / claude → codex | strong-model review | unchanged (stated in acceptance) | — |
| elsa-system-fallback · elsa-deep-answer · sysbot-agent cloud leg | codex → claude | local already tried in the tool loop | unchanged (they are the fallback after local failure) | — |
| moments-posted-check | codex → claude · reads "X hours ago" from screenshots | no rationale registered | local retest (follow-up) | image reading 38/38 |

## Hard-coded constants

| Constant | Value | Verdict |
| --- | --- | --- |
| `thinking.WORK` / `BATCH` | medium / high | BATCH added; former `runner.THINK_EFFORT = "medium"` now references WORK |
| `llm.DEFAULT_MAX_TOKENS` + `THINK_TOKENS` | 4000 + 1000…16000 | thinking budget separate, shrunk to window |
| `runner.INTERACTIVE_BUDGET_S` | 90 | unchanged (interactive still medium) |
| `listener.LLM_BUDGET_S` / `agent_loop.deadline_s` | 600 / 540 | unchanged (caps, not durations) |
| `qwen_tools.SEARCH_MAX_TOKENS` / `MAX_STEPS` | 2048 / 16 | unchanged (search tier has no thinking, no production call site) |
| `imapfetch.BODY_CHARS` (same in watch) | 6000 → 12000 | changed |
| `gmail_watch.toml max_per_run` | 6 → 12 | changed |
| `invest/extract BODY_CHARS` | 6000 | unchanged (ExampleBroker trade confirmations are short, no truncation seen) |
