# Graphs of one keepalive round

Behaviour and cadence: [idle-keepalive.md](idle-keepalive.md), [idle-keepalive-assistant.md](idle-keepalive-assistant.md); code
`idle/keepaliveflow.py` (the same-named functions in `keepalive.py` are only entries; read / write functions and cards stay there).

No checkpointer: cross-round state is in the DB (`draft.keepalive`). Write steps that call Muse persist `sent` before
calling; a `sent` seen next round counts as unknown, ⛔ never rerun by the graph. Renewal approval goes through the
[shared approval subgraph](idle-approval-graph.md).

## idle-keepalive (`tick`; each node does one step for each listed item, one item's error doesn't affect others)

<!-- flowgraph:idle-keepalive -->
```mermaid
graph TD
    START --> look_listed
    assistants --> renews
    cards --> status
    last_cards --> END
    look_listed -.->|empty| END
    look_listed -.->|go| cards
    prices --> assistants
    renews -.->|no_market| last_cards
    renews -.->|stale| stales
    stales --> last_cards
    status --> sync
    suggest_cards --> timeouts
    sync --> suggest_cards
    timeouts --> prices
```

## idle-keepalive-check (read-only: ask a batch of statuses in one sentence)

<!-- flowgraph:idle-keepalive-check -->
```mermaid
graph TD
    START --> check_look
    answered --> END
    ask_status -.-> not_sent
    ask_status -.-> pending
    ask_status -.->|approval| pending_approval
    ask_status -.->|reply| answered
    check_look -.-> gave_up
    check_look -.-> peek
    check_look -.-> quiet
    check_look -.-> retry_later
    check_look -.->|ask| hold_check
    check_look -.->|nothing_due| not_due
    check_look -.->|recent| not_due
    gave_up --> END
    held --> END
    hold_check -.-> held
    hold_check -.->|send| ask_status
    not_due --> END
    not_sent --> END
    peek -.->|approval| peek_approval
    peek -.->|reply| peek_reply
    peek -.->|skip| peek_skip
    peek -.->|waiting| peek_waiting
    peek_approval --> END
    peek_reply --> END
    peek_skip --> END
    peek_waiting --> END
    pending --> END
    pending_approval --> END
    quiet --> END
    retry_later --> END
```

## idle-keepalive-renew (renewal)

<!-- flowgraph:idle-keepalive-renew -->
```mermaid
graph TD
    START --> renew_look
    call_renew -.->|approval| renew_sheet
    call_renew -.->|cannot| renew_cannot
    call_renew -.->|claimed| renew_claimed
    call_renew -.->|give_up| renew_give_up
    call_renew -.->|retry| renew_retry
    call_renew -.->|unknown| renew_unknown
    cancel --> END
    claim_renew --> call_renew
    crashed --> END
    fresh_round --> renew_hold
    idle --> END
    late_allowed --> END
    late_ask --> END
    late_claim --> late_click
    late_click -.->|allowed| late_allowed
    late_click -.->|ask| late_ask
    late_click -.->|denied| late_denied
    late_click -.->|none| late_none
    late_click -.->|other| late_other
    late_denied --> END
    late_gone --> END
    late_look -.->|click| late_claim
    late_look -.->|gone| late_gone
    late_look -.->|lost| late_lost
    late_look -.->|wait| idle
    late_lost --> END
    late_none --> END
    late_other --> END
    renew_ask --> END
    renew_cannot --> END
    renew_claimed --> END
    renew_denied --> END
    renew_give_up --> END
    renew_held --> END
    renew_hold -.->|held| renew_held
    renew_hold -.->|send| claim_renew
    renew_look -.-> cancel
    renew_look -.-> crashed
    renew_look -.->|answering| idle
    renew_look -.->|fresh| fresh_round
    renew_look -.->|late| late_look
    renew_look -.->|retry| retry_round
    renew_look -.->|wait| idle
    renew_passed --> END
    renew_retry --> END
    renew_sheet -.->|ask| renew_ask
    renew_sheet -.->|denied| renew_denied
    renew_sheet -.->|passed| renew_passed
    renew_unknown --> END
    retry_round --> renew_hold
```

## idle-keepalive-assistant (the platform asks "sold yet?", answer from records)

<!-- flowgraph:idle-keepalive-assistant -->
```mermaid
graph TD
    START --> asst_look
    already_clear --> END
    answer_cannot --> END
    answer_claimed --> END
    answer_give_up --> END
    answer_retry --> END
    answer_unknown --> END
    asst_crashed --> END
    asst_held --> END
    asst_hold -.->|held| asst_held
    asst_hold -.->|send| claim_answer
    asst_idle --> END
    asst_look -.-> judge
    asst_look -.-> reask
    asst_look -.->|crashed| asst_crashed
    call_answer -.->|cannot| answer_cannot
    call_answer -.->|claimed| answer_claimed
    call_answer -.->|give_up| answer_give_up
    call_answer -.->|retry| answer_retry
    call_answer -.->|unknown| answer_unknown
    claim_answer --> call_answer
    judge -.->|answer| asst_hold
    judge -.->|clear| already_clear
    judge -.->|no_reading| owner_no_reading
    judge -.->|none| asst_idle
    judge -.->|not_active| owner_not_active
    judge -.->|unread| owner_unread
    owner_no_reading --> END
    owner_not_active --> END
    owner_unread --> END
    reask -.->|again| reask_again
    reask -.->|give_up| reask_give_up
    reask_again --> judge
    reask_give_up --> END
```

## idle-keepalive-stale (no questions for long → suggest a price drop, changed only when Alex taps)

<!-- flowgraph:idle-keepalive-stale -->
```mermaid
graph TD
    START --> stale_look
    activity -.-> research
    activity -.->|skip| stale_idle
    adopt_ask --> record_suggest
    at_floor --> END
    create_ask --> record_suggest
    orphan_asks -.->|adopt| adopt_ask
    orphan_asks -.->|create| create_ask
    record_suggest --> send_suggest
    research -.-> at_floor
    research -.->|suggest| orphan_asks
    send_suggest --> END
    stale_idle --> END
    stale_look -.->|quiet_long_enough| activity
    stale_look -.->|skip| stale_idle
```

## A late renewal approval sheet

The sheet may be for another item: check with `mismatch=skip` (on mismatch just don't tap, ⛔ don't deny). Look at the latest
reading before tapping: sold / delisted → ⛔ don't tap, tell Alex once; renewal conditions not met → don't tap yet.
Unrecognised / not tapped doesn't count as handled; later rounds keep looking (with a count limit).
Record `late_clicking` before tapping; if the next round still sees it = unknown whether it was tapped, ⛔ don't tap again
under a new id, send a card asking Alex to look.
