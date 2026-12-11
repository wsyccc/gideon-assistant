# Elsa / system bot conversation memory

> Audience: anyone changing `gateway/convomem.py`, the `convo_*` tables, or `build_context` / `remember` in the bot. Criteria live in the code header comments and tests; this page covers the why and the boundaries.

## Why
Context slimming should build on the NAS conversation archive. Previously a Lark thread relied only on the thread itself
(last 40 messages) + `slim.compress_history` truncating old turns to 80 chars, so facts from older turns (e.g. a
parent-teacher meeting time) were lost once they scrolled out of the window, and other threads could not see them.

## Reuse evaluation
- Options: (1) open-source memory layers like mem0 / Letta (MemGPT); (2) feed Lark threads into the NAS `~/transcripts` (the sessions-sync path); (3) our own PG tables (same DB as `school_content`).
- Maintenance / licence: mem0 and Letta are active, Apache-2.0, but ship their own vector store / service process and default to cloud models for extraction; sessions-sync only archives personal Claude / Codex session files, without Lark threads, tool results or retrieval.
- Security: family content (children, health) must not leave the network; (1) sends to OpenAI by default and switching to a local backend is a rewrite; (3) reuses local Qwen + local embeddings + the NAS DB, nothing leaves.
- Conclusion: build it (3). Follow sessions-sync's "NAS is the archive source of truth" convention and `school_cache`'s real[] vectors + in-DB cosine; never import dev-harness.

## Structure
| Item | Where |
| --- | --- |
| Tables | `0017_convo_memory.sql`: `convo_turn` (each turn's raw text + tool calls + ids of facts injected this turn + vector, idempotent on `(thread_key, message_id, role)`), `convo_tool_result` (full text of large tool results, id = `tr-N`), `convo_summary` (rolling thread summary + last consolidated turn), `convo_fact` (key facts: family owner / domain / vector / voided) |
| Write | `bot.remember` (after the reply is sent): void corrections first -> on first sight of a thread, backfill existing Lark messages -> write the user's words + reply (with tool calls / injected facts) -> `rollup`. Errors only go to stderr |
| Slimming | >= 14 unconsolidated turns or >= 5000 chars -> keep the last 6 turns verbatim; older ones + the old summary go to **local Qwen** (`llm.chat`, never cloud) to produce a <= 1200-char summary + key facts (JSON; `parse_rollup` enforces length and count in code); model unavailable / bad output -> no consolidation, retry next time |
| Prompt | `convomem.build_block`: summary + cross-thread facts (<= 5) + old snippets from this thread (<= 3, retrieved for the current question; tools carry only a summary + archive id) + unconsolidated recent turns; total <= 6000 chars; over budget, drop old snippets first, then facts; summary and recent turns are kept last |
| Retrieval | Same as school_content: in-DB keyword counts + cosine (local embeddings; >= 0.45 counts as a pure semantic hit); `facts` can filter by owner / domain |
| Corrections | `is_negation` (starts with 「不对 / 错了 / 不是」 ("wrong / not so"), pure code) -> facts in the previous bot reply's `fact_ids` are set `voided`, read back to confirm; `facts()` no longer returns them |
| Full tool output | `Memory.tool_result("tr-N")` |

## Source of truth
The four tables in the NAS gideon DB (rows are never deleted); the Lark thread itself remains the source for recent turns. Size: watch `convo_turn` row count; not a concern within a year, so no cleanup yet.

## Inferring changing facts
Facts are "what was said at the time" and may be stale: the prompt marks them "may be outdated, prefer the latest";
a family correction voids them immediately; date facts are written by the model as absolute dates based on thread time
(the summary prompt requires timestamps).

## Agent fallback
Consolidation / summaries use only the local model; if it is unavailable, no consolidation, and the prompt falls back to
`compress_history` (old behaviour), so replies are unaffected. Same for DB outages. Under pytest `default_memory` is None; never touches the real DB.

## Future changes / failure handling
- Bad summary / wrong fact: set `convo_fact.voided` to true (SQL); delete the `convo_summary` row to re-consolidate.
- Later: per-family-member authorisation for facts (Alex / Sam currently share facts in one bot), periodic cleanup of stale facts, a separate dashboard for the system bot.
