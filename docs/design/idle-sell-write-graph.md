# Resale chat graphs: the draft-writing parts

Continues [idle-sell-graph.md](idle-sell-graph.md); code `idle/sellflow.py`. Every DB write carries rev; conflicts take their own branch.

## idle-sell-drop (remove photos; with 「发吧」 (post it), finalize only if the new version reads back and the ad is unchanged)

<!-- flowgraph:idle-sell-drop -->
```mermaid
graph TD
    START --> drop_look
    drop_apply -.->|report| drop_report
    drop_apply -.->|seal| drop_seal
    drop_apply -.->|unconfirmed| drop_unconfirmed
    drop_approve --> END
    drop_look -.->|old| drop_old
    drop_look -.->|parse| drop_parse
    drop_look -.->|seen| drop_seen
    drop_look -.->|unshown| drop_unshown
    drop_old --> END
    drop_parse -.->|apply| drop_apply
    drop_parse -.->|unclear| drop_unclear
    drop_report --> END
    drop_seal -.->|approve| drop_approve
    drop_seal -.->|report| drop_report
    drop_seen --> END
    drop_unclear --> END
    drop_unconfirmed --> END
    drop_unshown --> END
```

## idle-sell-start (register an item)

<!-- flowgraph:idle-sell-start -->
```mermaid
graph TD
    START --> price_read
    already --> END
    bad_price --> END
    create --> fetch_photos
    fetch_photos --> fill
    fill -.->|no_price| tell_no_price
    fill -.->|pricing| tell_pricing
    fill -.->|shown| tell_shown
    fill -.->|unsent| tell_unsent
    fill -.->|writing| tell_writing
    known -.-> create
    known -.->|no_photo| need_photo
    known -.->|registered| already
    need_photo --> END
    price_read -.-> bad_price
    price_read -.->|ok| known
    tell_no_price --> END
    tell_pricing --> END
    tell_shown --> END
    tell_unsent --> END
    tell_writing --> END
```

## idle-sell-todo (write copy → research price → send preview; shared by chat and the timer)

<!-- flowgraph:idle-sell-todo -->
```mermaid
graph TD
    START --> todo_look
    compose_parked -.->|quiet| END
    compose_parked -.->|tell| tell_stuck
    market --> show_check
    note_failure -.->|quiet| END
    note_failure -.->|tell| tell_stuck
    price_check -.->|research| market
    price_check -.->|show| show_check
    show --> END
    show_check -.->|done| END
    show_check -.->|send| show
    tell_stuck --> END
    todo_look -.->|compose| write_copy
    todo_look -.->|parked| compose_parked
    todo_look -.->|priced| price_check
    write_copy -.->|failed| note_failure
    write_copy -.->|priced| price_check
    write_copy -.->|rewrite| write_copy
```

## idle-sell-edit (revise the draft from comments)

<!-- flowgraph:idle-sell-edit -->
```mermaid
graph TD
    START --> edit_look
    confirm_same --> END
    edit_add --> END
    edit_bad_price --> END
    edit_conflict --> END
    edit_look -.-> old_floor
    edit_look -.->|photos| edit_add
    edit_look -.->|words| edit_price
    edit_price -.-> recompose
    edit_price -.->|bad_price| edit_bad_price
    edit_price -.->|revise| revise_draft
    edit_report --> END
    not_edit --> END
    old_floor --> END
    recompose --> END
    revise_draft -.-> unchanged
    revise_draft -.->|changed| write_edit
    revise_draft -.->|failed| revise_failed
    revise_failed --> END
    send_edit --> edit_report
    unapplied --> END
    unchanged -.-> unapplied
    unchanged -.->|already| confirm_same
    unchanged -.->|ignore| not_edit
    write_edit -.->|conflict| edit_conflict
    write_edit -.->|send| send_edit
```

## When the copy can't be written

- `write_copy` blocked by code checks (privacy gate / placeholder words / missing fields) → rewrite with the reason (`rewrite`), at most `COMPOSE_TRIES` per round; the rewrite note echoes only
  "at home / missing info" words; addresses / phones / names are only named by category. The prompt also forbids "at home / my home"; the floor amount never enters the prompt.
- `note_failure` records count and reason in `chat.compose_fail`. A round blocked every time = stop (`parked`, the timer stops calling the model); all models unavailable is temporary and retried as usual.
- At the consecutive limit → `tell_stuck`: Elsa DMs Alex where it's stuck, once per stall (if "will retry" was said and it then stops, say so once more);
  unsent isn't recorded and is retried next round.
- Unparking: reply to that DM (or any revision message for the item) → `recompose`, his words go into `chat.copy_hints` for the rewrite, price / floor as before; changing photos unparks too.
  Only removing photos / changing the pickup location still goes through `revise_draft`.
