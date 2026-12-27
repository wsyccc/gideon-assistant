# Escalation-fallback subgraph (design on the LangGraph base)

> Rule: "what the program can't do ⛔ isn't dumped on Alex; escalate through the models to self-heal first", implemented as
> "a generic escalation-fallback subgraph on LangGraph: one node per tier, fail → escalate, all fail → interrupt to Alex,
> no more hand-written escalation branches in programs".
> Main page `langgraph-flows.md`; inventory `langgraph-inventory.md`.

## Why one generic subgraph

The inventory found "program → Qwen → Codex → agy → Claude" hand-copied 6+ times (see "first instances" below), each
missing something. Typical fault: a tier acted but the read-back failed, and the next tier redoes it from scratch.

## Division of labour with runner

- `runner.run_agent` is unchanged and is the **single-tier primitive**: a tier node only calls
  `run_agent(task, chain=(this tier,))`. Account down / rate-limited / not installed = tier failed, escalate (account
  switching stays with the pool).
- Call sites that only need one structured answer keep `run_agent(task)` on CHAIN, ⛔ not converted; the subgraph is for
  "the program is stuck and must self-heal / output needs code verification".
- Consults within the Qwen tier are tier behaviour, not escalation; `consult_limit` used up = tier failed.
- Tier order comes only from `runner.active_chain`; each tier's model / effort belongs to runner + `modeltiers` (the
  interactive Qwen tier thinks by default); the subgraph changes neither.

## Interface (`gideon.agents.ladder`, built only via `adapters/flowgraph.py`)

```python
def ladder(name, *, program, ask, act, check, allowed, tiers=CHAIN, backends=None, run=None, checkpointer=None)
#   program(state) -> Outcome          original code (read, rerunnable); ok = no model; raise = stuck, error text is the scene
#   ask(state, tier) -> AgentTask|None this tier's task (expect=json, must contain action; tools read-only, level forced normal); None = nothing to ask
#   act(state, Action) -> ActResult    run an allowlisted action (writes via the executor); raise = unknown
#   check(state) -> bool               code read-back that it is fixed (⛔ no model self-report)
#   run(task, chain=(tier,))           injected single-tier call; default runner.run_agent(task, backends, chain=(tier,))
#   checkpointer / wait                with checkpointer = interrupt for Alex + act reads back first; without = record reason, END; pass wait=True when mounted in a parent graph with checkpoints
```

- `Outcome(ok, stuck, scene, result)`: `stuck` plain-words symptom; `scene` masked context (⛔ no secrets, also checked
  before checkpoint writes).
- `Action(name, args, why)`: the model replies `{"action": name, "args": {...}, "why": ...}` (without `args` the other keys
  are taken, e.g. `index`); `none` = do nothing (tier failed). `name ∉ allowed` → `refused`, escalate, ⛔ not executed. An
  allowlisted name matching `ladder.NEVER` (enable / send / pay / delete / authorize kinds, substring, err on blocking)
  **raises at build time**; call sites' finer filters still apply (e.g. `musepopup.FORBIDDEN`).
- `ActResult.status ∈ {done, failed, unknown}`: `failed` = failed before the side effect, may escalate; `unknown` (or act
  raised, or check raised after acting) = may have taken effect unverified → **stop escalating, hand to Alex**.
- Prompts for non-qwen tiers pass `scrub_for_cloud` before leaving; model words / prompts in `tried` are cut to `CLIP` and
  `creds.scrub`bed.
- Hard cap `recursion_limit = 3 × tiers + 8` (steps of one round; when mounted, the parent's applies).

State `LadderState` (TypedDict):

| Field | Meaning |
| --- | --- |
| `goal` | what to achieve (one plain sentence from the caller) |
| `stuck` / `scene` | symptom and context from the program tier |
| `tier` | current tier (`program` / tier name) |
| `order` | this round's tier order (computed once by `active_chain(tiers)` when the program tier got stuck) |
| `rnd` | round number (Alex's "fixed it, try again" +1; routing looks only at this round's tiers) |
| `tried` | `[{rnd, tier, status, action, detail, ms, prompt?, answer?}]`; tier row status = ok/failed/refused/unavailable/unknown |
| `fixed` / `fixed_by` | `check` read back true / the tier that fixed it (fixed by itself without acting = `self`) |
| `ok` / `result` | the program tier (or rerun after fix) produced output |
| `ask_alex` | plain-words reason for handing to Alex (empty = no need) |
| `alex` | Alex's answer `retry` / `drop` |

## Graph

<!-- flowgraph:ladder -->
```mermaid
graph TD
    START --> program
    act --> verify
    agy -.-> act
    agy -.->|skip| verify
    ask_alex -.->|drop| END
    ask_alex -.->|retry| program
    claude -.-> act
    claude -.->|skip| verify
    codex -.-> act
    codex -.->|skip| verify
    program -.-> agy
    program -.-> claude
    program -.-> codex
    program -.-> qwen
    program -.->|exhausted| ask_alex
    program -.->|ok| END
    qwen -.-> act
    qwen -.->|skip| verify
    rerun -.->|ok| END
    rerun -.->|stuck| ask_alex
    verify -.-> agy
    verify -.-> claude
    verify -.-> codex
    verify -.-> qwen
    verify -.->|exhausted| ask_alex
    verify -.->|fixed| rerun
    verify -.->|unknown| ask_alex
```

- `program` runs the original code, ok → END; stuck records `stuck/scene`, computes `order` → first available tier
  (`after_program`); none → `ask_alex`.
- Tier node (read-only): `ask` → `run(chain=(tier,))` → allowlist / `NEVER` words in args / args >4 levels / masking would
  change args → refused; `picked` goes to `act`, else `verify`.
- `act` (the only external side-effect node): action carries `request_id = ladder:<name>:<run_id>:<round>:<tier>`; with a
  checkpointer it reads back first and doesn't act if already fixed (process died after acting, before checkpoint: resume
  doesn't redo).
- Text entering state (symptom / scene / args / result / model words) passes `creds.scrub` + the checkpoint gate's key
  shapes; entries with key-like names are dropped whole.
- `verify` runs `check` after every tier (also when nothing was done: a popup that left by itself is `self`; after done /
  unknown a true read-back credits that tier); exits = fixed → `rerun` / `unknown` → `ask_alex` / next tier / tiers
  exhausted → `ask_alex`.
- `rerun`: run the program tier again for `result`; still stuck → `ask_alex`.
- `ask_alex`: with checkpointer = `interrupt({flow, name, goal, reason, scene, tried})`, resume `{"choice": "retry"}` →
  `program` (new round), anything else → END; without = record reason, END (synchronous call sites like Muse). Cards are
  the caller's / parent graph's decision node (`decide-graph.md`); standalone `run_thread(app, "ladder-<name>", business id)`.
- `learn=False`: the call site's `check` is not a real read-back (model only judges the cause, e.g. `idle/publishheal`),
  ⛔ not into the mistake book.
- Mistake book: Qwen tried this round (not undeployed) and failed, a cloud tier acted and read back fixed →
  `safe_record(SIGNAL_EXIT_GATE, source="ladder:<name>")` with the fixing tier's prompt + words, Qwen's words, the scene
  and a `tried` summary.

First instances, test requirements, evaluation of existing solutions and design-principle sections: `langgraph-ladder-2.md`.
