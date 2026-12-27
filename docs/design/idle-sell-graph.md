# Graphs of the resale conversation: one message / one model action

Behaviour: [idle-chat-sell.md](idle-chat-sell.md); code `idle/sellflow.py`, the same-named functions in `sell.py` are only entries.
The four graphs for deleting photos, registering, editing the draft and adding copy: [idle-sell-write-graph.md](idle-sell-write-graph.md).

No checkpoints: draft state is in the DB (writes always carry rev), one message runs through in one turn; redelivery is recognized by message id. Rules, texts and read / write functions stay in `sell`.

## idle-sell(`sell.handle`)

<!-- flowgraph:idle-sell -->
```mermaid
graph TD
    START --> intake
    add_photos --> END
    address -.-> mixed
    address -.->|ignore| not_ours
    address -.->|read| read_kind
    approved --> END
    ask_cancel --> END
    asked_photo --> END
    cancel -.-> withdraw
    cancel -.->|asked| ask_cancel
    cancel -.->|unnamed| not_ours
    comment --> END
    consent -.-> not_reply
    consent -.-> replayed
    consent -.->|approve| approved
    dedupe -.-> address
    dedupe -.-> repeated
    dedupe -.->|read| read_kind
    duplicate --> END
    edit --> END
    gone --> END
    hold --> END
    intake -.->|photos| photo_target
    intake -.->|sell| register
    intake -.->|turn| locate
    keep_photos --> END
    locate -.-> gone
    locate -.->|found| dedupe
    locate -.->|nothing| not_ours
    locate -.->|unreadable| not_ours
    mixed --> END
    not_ours --> END
    not_reply --> END
    photo_target -.->|add| add_photos
    photo_target -.->|keep| keep_photos
    read_kind -.-> cancel
    read_kind -.-> comment
    read_kind -.-> edit
    read_kind -.-> hold
    read_kind -.-> vague
    read_kind -.->|approve| consent
    read_kind -.->|chitchat| not_ours
    read_kind -.->|which| which_item
    refused --> END
    register -.-> refused
    register -.-> started
    register -.->|dup| duplicate
    register -.->|no_photo| asked_photo
    repeated --> END
    replayed --> END
    started --> END
    vague --> END
    which_item --> END
    withdraw --> END
```

## idle-sell-model (`sell.model_turn`, code guard after the model picks an action)

<!-- flowgraph:idle-sell-model -->
```mermaid
graph TD
    START --> turn_intake
    add_empty --> END
    add_inbox --> END
    add_seen --> END
    add_unclear --> END
    cancel_check -.->|confirmed| passthrough
    cancel_check -.->|unclear| cancel_unclear
    cancel_unclear --> END
    changed --> END
    drop_prepare -.->|drop| turn_drop
    drop_prepare -.->|split| drop_split
    drop_split --> END
    edit_prepare -.->|edit| turn_edit
    edit_prepare -.->|vague| edit_vague
    edit_vague --> END
    inbox_look -.->|add| add_inbox
    inbox_look -.->|empty| add_empty
    inbox_look -.->|seen| add_seen
    new_photos --> END
    no_photo --> END
    no_target --> END
    not_sell --> END
    old_preview --> END
    passthrough --> END
    publish --> END
    publish_check -.-> seal
    publish_check -.->|not_reply| turn_not_reply
    publish_check -.->|replayed| turn_replayed
    publish_check -.->|unclear| publish_unclear
    publish_unclear --> END
    seal -.->|lost| seal_lost
    seal -.->|sealed| publish
    seal_lost --> END
    stopped --> END
    turn_drop --> END
    turn_edit --> END
    turn_intake -.-> no_photo
    turn_intake -.-> not_sell
    turn_intake -.->|existing| turn_target
    turn_intake -.->|register| turn_register
    turn_not_reply --> END
    turn_register --> END
    turn_replayed --> END
    turn_target -.-> add_unclear
    turn_target -.-> changed
    turn_target -.-> new_photos
    turn_target -.-> no_target
    turn_target -.-> old_preview
    turn_target -.-> passthrough
    turn_target -.-> unread
    turn_target -.->|add_from_inbox| inbox_look
    turn_target -.->|cancelled| stopped
    turn_target -.->|cancel| cancel_check
    turn_target -.->|drop| drop_prepare
    turn_target -.->|edit| edit_prepare
    turn_target -.->|publish| publish_check
    unread --> END
```

## Reading boundaries

- Delisting: if the original words carry quotes / a question mark (「不卖了？」 "not selling?") ⛔ do not delist, only ask them to say it plainly; a confirmation with quoting / a question inside a degraded merged batch only gets a follow-up question, ⛔ never calls the model as an edit.
- A floor price in a replayed message (redelivered after restart) ⛔ is not written, and the reply says it was not changed; other changes in the same message are applied.
- Comments on a current preview whose reply was not read back: resend it and say plainly 「这条意见还没执行」 ("this comment has not been applied yet"); floor-only changes are the exception and are written (only a new read-back preview counts).
