# Structured output: runner.run_structured

> Question: is Pydantic AI useful? Conclusion: **don't adopt the whole framework** (it would clash with runner, the account pool and LangGraph); **take only the structured-output validation**, placed under runner.
> Model calls still go only through `runner.run_agent` (local Qwen → Codex → agy → Claude); pydantic only judges "fields + types right or not, and how to re-ask".

## Existing-solution review

| Candidate | Maintenance | License | Security / conflicts | Verdict |
| --- | --- | --- | --- | --- |
| pydantic (library) | very active, 2.14.4 already in .venv (langgraph / langchain-core dependency) | MIT | pure local validation, no network | use: field / type / error messages ready-made |
| Pydantic AI (agent framework) | active | MIT | own model clients / retries / tool loop, bypasses runner and pool (⛔ safety.agent-via-runner), clashes with LangGraph flows | no |
| instructor / outlines etc. | active | MIT / Apache | same: own model clients (or self-hosted inference); outlines needs engine internals | no: Qwen's constrained output is done in the local_llm engine layer |
| hand-written type checks | — | — | status quo: each call site has its own `required_keys` + `isinstance`, inconsistent, no re-ask | replaced |

Conclusion: use only pydantic's validation, keep model calls in runner (no agent framework or its clients).

## Usage

```python
from gideon.agents.runner import AgentTask, run_structured
res = run_structured(AgentTask(name="x", prompt=...), MyModel)    # MyModel(BaseModel)
if res.ok: use(res.value)          # validated object; res.data = the raw JSON that passed
else:      fall_back(res.kind, res.errors)    # kind = agent_failed | invalid; value / data are None
```

| Step | What it does |
| --- | --- |
| ① | the model's **required fields** (no default; alias first) are merged into `required_keys`; `expect=json`; `json_schema` = the model's JSON Schema |
| ② | `run_agent` runs the chain (JSON missing required keys = that tier `invalid_output`, falls to the next as usual) |
| ③ | `model_validate` (fields / types / values); optional `check(value)` for the caller's **semantic check** (date ranges, cited ids…), returning a reason string |
| ④ | failed → original prompt + "field path: reason (received: first 40 chars of the bad value)" + the required JSON Schema, **re-ask `retries` times (default 1)**; call sites with their own layout pass `reask=` |
| ⑤ | still failed → `ok=False, kind="invalid"`, **⛔ no partial data / defaults** |

- No result from the whole chain (unavailable / rate limit / timeout / pool has no account) = infrastructure failure, `kind="agent_failed"`, **no re-ask** (asking again only burns the pool).
- "The model replied but no JSON with required keys" (last tier `invalid_output`) counts as failed validation and is re-asked with the reason.
- **write / device tool tiers are never re-asked** (it would replay side effects); once a tier returns JSON with the required keys `run_agent` doesn't fall further, so wrong values are fixed by re-asking the whole chain; for per-tier control loop with `chain=(tier,)`.
- `reask` returning empty = can't ask again (deals extraction's Claude tier stops when the prompt plus reason exceeds the command-line limit).
- The first ask leaves **the original prompt untouched** (call sites already state the format; another schema only costs tokens); the schema is given only on re-ask.
- All criteria are in `agents/structured.py`; `run_fn` resolves `runner.run_agent` at call time by default (injectable).
- Call-site registration: `agentuse.CALL_MARKS` also scans `run_structured`; `agent_uses.toml` entries as usual.
- Dependency: `requirements-runtime.txt` pins `pydantic==2.14.4` (previously only pulled in transitively).

## Constraining local Qwen by JSON schema

- local_llm client (v0.5.1, `client/core.py`) and server (`serve/api.py` `CHAT_OPTIONAL`) both have `response_format`, **passed through to the engine** (`docs/integration/api.md`);
  Qwen4-35B oq8e with `xgrammar` follows `json_schema` strictly; Inkling-2 mini's 27B doesn't support it. So **Gideon doesn't implement constraints itself**.
- Gideon side: `LocalLLM.chat(..., response_format=)` passes through; `QwenBackend` gives it only on Qwen tiers with **no tools and no consult tool** (`consults=0` or not enough time to consult) (grammar constraints would block tool calls);
  engine errors / rejects → retry once without the constraint (pydantic still validates).
- ⚠ Neither switched call site gets the constraint today (deals uses `REVIEW_CHAIN`, conflict parsing's Qwen tier has the consult tool); it needs `consults=0` with a stated reason.
- Not verified on hardware (no `gateway.toml` here); unit tests only lock "pass the schema, step back if rejected".

## First two call sites switched

| Call site | Models | Semantic check (unchanged) |
| --- | --- | --- |
| deals extraction `deals/extract.py` `make_agent` | `ExtractOut` (offers / lookups / queries required lists; other keys allowed, `extra=allow`), `FillOut` (judged / fills required) | `extract.check` / `check_fills`: cited material ids, amounts and dates in the cited passages… passed via `check=` into the same re-ask |
| conflict-reply parsing `course_change/conflict.py` `parse_reply_real` | `ClashReply`: choice ∈ stop/keep/skip/empty, from / resume = empty or YYYY-MM-DD (null as empty) | `check_reply` unchanged (date range, order, within 60 days past / 400 days ahead) |

Deals extraction keeps its `TIER_TRIES`=2 behaviour via `run_structured(chain=(tier,), retries=TIER_TRIES-1)`, plus pydantic checks of top-level keys / types.
ClashReply ignores date fields for keep / skip; parse-failure logs hold only kind / rounds / count.
Conflict-reply parsing had no re-ask before; wrong values / date formats are now re-asked once.

## Old vs new replay and rollout

Replay results and how to roll out (call sites ranked by risk): `structured-output-rollout.md`. In short: on the codex tier the two sites behave identically with zero re-asks; the value is with weak models (Qwen) and format drift, unit tests lock the re-ask path.

## Source of truth, derivation, fallback

- Truth: `structured.py` and each site's pydantic model; JSON Schema is generated, ⛔ never hand-copied. pydantic's version: `requirements-runtime.txt`.
- Metrics: `StructuredResult.asks / kind`. Engine support for `response_format` isn't cached; call sites come from `agentuse.call_sites()`.
- After one re-ask still failing → `ok=False`; the caller follows its `agent_uses.toml` fallback (conflict: tell Alex 「没听懂」, didn't understand; deals: next tier). ⛔ No silent defaults.
## Future changes / failure handling

- A stricter engine only makes first answers pass more often.
- A too-strict model rejects good answers → loosen the field (check `res.errors` / `rounds`), don't disable validation.
- pydantic owns shape, `check_*` owns meaning; don't write both.
