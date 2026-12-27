# The graphs of one buyers round

Behaviour: [idle-buyers.md](idle-buyers.md), [idle-relay-approval.md](idle-relay-approval.md); code `idle/buyersflow.py`
(the same-named functions in `buyers.py` are just entry points; read/write functions and cards remain there).

No checkpoint: cross-round state is in `idle_ask.relay` and state files. Steps sent to Muse record `sent` / `approving` before calling; a step found without a recorded result next round
is treated as unknown, ⛔ never rerun by the graph. Price-change approval uses the [shared approval subgraph](idle-approval-graph.md).

## idle-buyers (`tick`; a failing step is recorded in the result without holding up later ones)

<!-- flowgraph:idle-buyers -->
```mermaid
graph TD
    START --> begin
    begin --> cards
    cards --> reconcile
    inbox --> push
    problems --> save
    push --> problems
    reconcile -.->|has_listed| rules
    reconcile -.->|no_listed| relay
    relay --> sales
    rules --> relay
    sales -.->|has_listed| inbox
    sales -.->|no_listed| push
    save --> END
```

## idle-relay (one confirm card: pass Alex's decision to Muse)

<!-- flowgraph:idle-relay -->
```mermaid
graph TD
    START --> relay_look
    call_muse -.-> done
    call_muse -.-> give_up
    call_muse -.-> refused
    call_muse -.-> retry
    call_muse -.->|approval| to_sheet
    call_muse -.->|unknown| lost
    claim_relay --> call_muse
    click_lost --> END
    crashed --> END
    done --> END
    followup --> END
    give_up --> END
    held --> END
    hold_check -.-> held
    hold_check -.->|send| claim_relay
    lost --> END
    refused --> END
    relay_look -.-> click_lost
    relay_look -.-> crashed
    relay_look -.-> skip
    relay_look -.->|allowed| followup
    relay_look -.->|approval| sheet
    relay_look -.->|todo| hold_check
    retry --> END
    sheet --> END
    skip --> END
    to_sheet --> END
```

## idle-relay-followup (look back at Muse's reply after approval)

<!-- flowgraph:idle-relay-followup -->
```mermaid
graph TD
    START --> follow_look
    covered --> END
    follow_look --> follow_peek
    follow_peek -.-> covered
    follow_peek -.-> price_timeout
    follow_peek -.-> reapprove
    follow_peek -.-> seen_again
    follow_peek -.-> timeout
    follow_peek -.->|no| reply_no
    follow_peek -.->|ok| reply_ok
    follow_peek -.->|wait| keep_waiting
    keep_waiting --> END
    price_timeout --> END
    reapprove --> END
    reply_no --> END
    reply_ok --> END
    seen_again --> END
    timeout --> END
```

## idle-inbox (read buyer conversations when due)

<!-- flowgraph:idle-inbox -->
```mermaid
graph TD
    START --> seed
    archive -.-> archive_failed
    archive -.->|process| process_peeked
    archive_failed --> END
    ask_muse -.-> not_sent
    ask_muse -.-> pending
    ask_muse -.->|approval| pending_approval
    ask_muse -.->|reply| process_reply
    gave_up --> END
    hold_inbox -.->|ask| ask_muse
    hold_inbox -.->|held| inbox_held
    inbox_held --> END
    not_due --> END
    not_sent --> END
    peek -.->|approval| peek_approval
    peek -.->|reply| archive
    peek -.->|skip| peek_skip
    peek -.->|waiting| peek_waiting
    peek_approval --> END
    peek_skip --> END
    peek_waiting --> END
    pending --> END
    pending_approval --> END
    process_peeked --> END
    process_reply --> END
    quiet --> END
    seed -.-> gave_up
    seed -.-> not_due
    seed -.-> peek
    seed -.-> quiet
    seed -.->|ask| hold_inbox
```

## idle-rules (standing rules: sent only when the version changes)

<!-- flowgraph:idle-rules -->
```mermaid
graph TD
    START --> rules_look
    rules_acked --> END
    rules_held --> END
    rules_hold -.->|held| rules_held
    rules_hold -.->|send| send_rules
    rules_idle --> END
    rules_look -.->|cooling| rules_idle
    rules_look -.->|current| rules_idle
    rules_look -.->|due| rules_hold
    rules_not_acked --> END
    rules_not_sent --> END
    send_rules -.->|acked| rules_acked
    send_rules -.->|not_acked| rules_not_acked
    send_rules -.->|not_sent| rules_not_sent
```
