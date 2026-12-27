# The graph of one gateway conversation turn (split from gateway.md)

## One turn is one graph, `gateway-handle`

`agent.handle` only packs the arguments into a `Request` and runs the graph `handleflow.py`; tool calls are in `turntools.py`, outbound gates in `turngates.py`,
request / state / result types in `turnstate.py`, the system prompt in `sysprompt.py`. Gate order is priority: leak → cache verification → original mail → deals →
exhaustiveness → sources → links → gaps. A gate rejection goes through `bounce` (counted on `Turn`, only in rounds that offer tools); no checkpoints (the state is live objects,
replay protection for write capabilities is in the executor). Step cap `handleflow.step_limit` (LangGraph's default 25 is far too low).

<!-- flowgraph:gateway-handle -->
```mermaid
graph TD
    START --> identify
    bounce --> model
    compact -.->|again| model
    compact -.->|spent| out_of_rounds
    deals_answer --> finish
    deliver --> finish
    finish --> END
    gate_bypass -.-> bounce
    gate_bypass -.->|done| finish
    gate_bypass -.->|pass| gate_mail
    gate_deals -.-> bounce
    gate_deals -.->|code| deals_answer
    gate_deals -.->|done| finish
    gate_deals -.->|pass| gate_exhaust
    gate_exhaust -.-> bounce
    gate_exhaust -.->|pass| gate_source
    gate_gap -.-> bounce
    gate_gap -.->|pass| deliver
    gate_leak -.-> bounce
    gate_leak -.->|done| finish
    gate_leak -.->|pass| gate_bypass
    gate_leak -.->|run_text| run_text_tools
    gate_link -.-> bounce
    gate_link -.->|done| finish
    gate_link -.->|pass| gate_gap
    gate_mail -.-> bounce
    gate_mail -.->|pass| gate_deals
    gate_source -.-> bounce
    gate_source -.->|done| finish
    gate_source -.->|pass| gate_link
    identify -.->|denied| END
    identify -.->|ok| select_tools
    model -.->|done| finish
    model -.->|overflow| compact
    model -.->|reply| gate_leak
    model -.->|tools| run_tools
    out_of_rounds --> finish
    run_text_tools -.->|again| model
    run_text_tools -.->|spent| out_of_rounds
    run_tools -.->|again| model
    run_tools -.->|done| finish
    select_tools --> model
```

## Where rejections and degradation go (fixed together)

- When a deals question carries 「帮我盯着 / 别盯了」 (watch it for me / stop watching), the tools offered after a rejection are `deals.search` + the three tracking ones (`turngates.deals_retry_caps`);
  creating a watch only adds `deals.track`, cancelling only `deals.untrack`, just asking for the list adds no write; write tools already succeeded / pending / unknown this round are not offered again, nor after a link rejection (replay protection).
- The next step of a Feishu-side answer is decided in one place: `nextstep.next_step` (send / confirm card / escalate / deals code fallback / original mail not read),
  reply `result_kind` = done / unsure / degraded / write awaiting confirmation. Both degradation lists are there too.

## System threads (moved from the feature card)

- `notify_ctx` stores the notification body (after `scrub_for_cloud`, cut to 1500 chars) into the thread prompt; every non-conversation category in `notify.toml` registers `evidence_paths` (netsec.* → latest.json / cache / reports etc.), missing registration is caught by `test_every_system_category_registers_evidence_paths`; a read-only tool `probe_upstream` (HEAD only, public https, no redirects, no credentials; reads Last-Modified to judge a late upstream release).

## Hiding capabilities per turn

`agent.handle(hidden_caps=…)`: capabilities listed for this turn don't enter the candidate tool table (`handleflow._pick_tools`, the fallback full catalog excludes them too), and a model calling them anyway is rejected in `turntools.run_tool`. The Feishu layer uses it on photo / selling messages to hide `idle.register` (`idle-chat-sell-entry.md`).
