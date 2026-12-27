# Three flow diagrams of the notification exit (PushFlow / DeliverFlow / AlertFlow)

> LangGraph migration (inventory: `langgraph-inventory.md`). Send semantics (DM / group thread / dedicated group / urgent /
> chunking / verbatim forwarding / back to the original thread) remain in `notify-feishu.md`, `lark-long.md`,
> `owner-dm.md`, `reply-to-thread.md`; dedup / session gate background in `notify-dedup.md`; public MCP alert semantics in
> `public-mcp.md`. This page covers structure only: nodes, named edges, join points, and the "degraded branch exits early
> and skips wrap-up" fix.

## Why graphs

The two big functions nested try blocks / closures with degradation and wrap-up scattered; **any early raise skipped the
later wrap-up** (first chunk delivered, a continuation failed, and urgent / Bark copy / notify_ctx were all skipped). As a
graph each degradation is a named edge, and unknown results only record state, reach the same wrap-up node, then raise.

## PushFlow (`src/gideon/notifyflow.py`, thin executor handler entry `connectors/notify.py::owner_push`)

- `gate` exit gate: category lookup + plain-language gate (verbatim classes skip it). `dedup`: 24 h same-text read-back
  (injected `_recent_duplicate`).
- `session` session gate: dev sessions default to dry-run / one real push per session; dedup hit → no re-push; the attempt
  is recorded before a real push.
- `bark` direct Bark (mode=bark or uncategorised); `feishu` Feishu exit subgraph (next section); `fallback` Feishu failed
  before sending → Bark fallback (only classes with `bark_fallback`); `also` Bark copy (`also_bark` classes; sent if Feishu
  delivered or unknown after the first chunk delivered; not if the first chunk wasn't confirmed).
- `finish` the only wrap-up: final result (force / dispatch_session traces) or the BeforeEffectError /
  RemoteOutcomeUnknown to raise.
- Bark send / dedup functions are looked up by name by the thin entry and injected (tests still stub `notify.send` /
  `notify._recent_duplicate`); the dedup function lives in notifyflow and notify.py re-exports it.

<!-- flowgraph:notify-push -->
```mermaid
graph TD
    START --> gate
    also --> finish
    bark --> finish
    dedup -.->|bad| finish
    dedup -.->|ok| session
    fallback --> finish
    feishu -.->|also_bark| also
    feishu -.->|before_bark| fallback
    feishu -.->|deduped| finish
    feishu -.->|done| finish
    feishu -.->|failed| finish
    finish --> END
    gate -.->|bad| finish
    gate -.->|ok| dedup
    session -.-> bark
    session -.-> feishu
    session -.->|deduped| finish
    session -.->|dry_run| finish
    session -.->|used| finish
```

## DeliverFlow (`src/gideon/notifydeliver.py`, `notifyfeishu.deliver` is its thin shell)

- `precheck` checks before sending + chunking + body; `prepare` gets the client, uploads images, builds card / continuations.
  Failures in both are `before` (no side effect).
- `plan` orders recipient routes (dedicated group / group thread + DMs to others / all DMs fallback=dm when the group isn't
  configured / Alex with an eligible source thread → back to the original thread), `pick` takes them one by one.
- `chat` / `group` / `dm` only prepare "how the first chunk is sent", all into `card`: explicit refusal → `text`; unknown but
  the connector recorded a sent part → `partial` straight to `post` (⛔ no continuations) (verbatim refused: nothing sent →
  `before`, else unknown); `anchor` checks the original message, mismatch → `fallback`; `thread` replies with retries (same
  uuid), all explicitly refused → `fallback`.
- `fallback`: before falling back to DM, check same-text dedup for DMs again; found → don't send, record `deduped_dm`; else
  → `dm` (via=dm(thread-fallback)).
- `conts` continuations; `post` wraps up this item (dedicated-group read-back, group thread root registration, reply
  read-back, thread_error record), done whenever the first chunk went out, even if the result is unknown.
- Unknown → `close` (⛔ no later recipients) → urgent → `record` → `finish`, the shell raises NotifyUnknown; normal →
  verbatim `readback` → urgent → `record` → `finish`.

<!-- flowgraph:notify-deliver -->
```mermaid
graph TD
    START --> precheck
    anchor -.->|bad| fallback
    anchor -.->|ok| thread
    card -.->|before| finish
    card -.->|no_card| text
    card -.->|partial| post
    card -.->|rejected| text
    card -.->|sent| conts
    card -.->|unknown| close
    chat --> card
    close -.-> record
    close -.-> urgent
    close -.->|verbatim| readback
    conts --> post
    dm --> card
    fallback -.->|dup| pick
    fallback -.->|send| dm
    finish --> END
    group --> card
    pick -.-> chat
    pick -.-> dm
    pick -.-> group
    pick -.->|done| close
    pick -.->|thread| anchor
    plan --> pick
    post -.->|next| pick
    post -.->|stop| close
    precheck -.->|before| finish
    precheck -.->|ok| prepare
    prepare -.->|before| finish
    prepare -.->|ok| plan
    readback -.-> record
    readback -.-> urgent
    record --> finish
    text -.->|partial| post
    text -.->|sent| conts
    text -.->|unknown| close
    thread -.->|partial| post
    thread -.->|rejected| fallback
    thread -.->|sent| conts
    thread -.->|unknown| close
    urgent --> record
```

## AlertFlow (`src/gideon/mcpgw/alertflow.py`, `mcpgw/cli.py::_alert_send` is its thin shell)

Check the journal (already rerouted to push → push; first card send past the Feishu uuid dedup window → no resend) →
prepare (recipients + token; fails with no card ever possibly sent → Bark classes only) → card (explicit refusal → push
Feishu text DM class; unknown / possibly sent before → raise) → push → wrap up. Record before acting, raise failures back to
the Alerter as they are; imported inside `_alert_send` (the kill switch doesn't depend on the graph library).

<!-- flowgraph:mcpgw-alert -->
```mermaid
graph TD
    START --> journal
    card -.->|fail| finish
    card -.->|rejected| push
    card -.->|sent| finish
    finish --> END
    journal -.-> prepare
    journal -.-> push
    journal -.->|stale| finish
    prepare -.-> card
    prepare -.->|bark| push
    prepare -.->|fail| finish
    push --> finish
```

## Checkpoints and side effects

No checkpointer anywhere: one push = one executor call (receipt + request_id handle replay, Feishu uuid dedup), the alert's
cross-round state is in the Alerter journal; ⛔ never rely on graph reruns to send. Outbound notices read no external
messages, so no duplicate processing.

## Fixed along the way

Locks are in `tests/test_notifyflow.py`. Failed continuation no longer raises early → goes close / urgent / record + Bark
copy; dedup check before DM fallback (`dm_dup`); a running receipt only counts for the same thread; ordinary requests skip
old shared.* receipts + a running send-on-behalf counts only phase=effect; dispatch cards continue (`_dispatch_rest`);
timing changed to relative bounds (`test_mcpgw.py`). Sweeping "you needn't do anything" alerts is not a degradation-chain
problem (needs alert categories / thresholds) and is not fixed here.

## Off-the-shelf evaluation

- Candidates: ① LangGraph (the repo's only multi-step flow framework); ② keep hand-written try / closures; ③ Temporal / Prefect.
- Maintenance: LangGraph pinned with one adapter layer; ③ needs resident services.
- License: LangGraph MIT; ③ costly to self-host.
- Security: pure local library, no ports or credentials; the adapter forces tracing off on import.
- Conclusion: use as-is: LangGraph (via `adapters/flowgraph.py`) — evaluated in `langgraph-flows.md`; migrate per the rule.

## Source of truth and periodic checks

- Flow structure = `build_app` in the three modules; this page's mermaid is checked by `tests/test_notifyflow.py::test_*_mermaid_matches_doc`.
- Categories / destinations = `config/notify.toml`; dedup semantics = `notifyflow._recent_duplicate` / `_same_place`.

## How changing facts are derived

Nothing changing is hard-coded: recipients / groups / Bark copy come from the category table live; the Feishu dedup window
(`alertflow.CARD_DEDUPE_S`) is Feishu's 1-hour uuid window minus a margin.

## Agent fallback

No model (the plain-language gate is in `plainout` with its own fallback); the exit is all code branches.

## What will change / failure handling

- New destination / degradation: add a node + named edge + an FG.route test + a whole-graph case, update this page; ⛔ don't
  stuff try blocks back into nodes.
- A degradation stops working: see which edge is red in `tests/test_notifyflow.py`, then deliveries / thread_error /
  deduped_dm in the receipt.
