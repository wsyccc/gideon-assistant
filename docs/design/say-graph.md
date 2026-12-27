# The `say()` graph (split out of say.md)

## Graph `say`

`say()` only loads `SayTurn` and runs the graph; nodes and conditional edges are in `say.py`, each terminal node produces a `SayResult` (narration inside the node). No checkpoint:
one question one answer; replay protection for `onboard_item` pushes is in the executor.

<!-- flowgraph:say -->
```mermaid
graph TD
    START --> identify
    ask_expert --> END
    ask_which --> END
    fallback_reply --> END
    identify -.->|denied| END
    identify -.->|ok| search_catalog
    onboard_item --> END
    pick_expert -.->|expert| triage
    pick_expert -.->|none| fallback_reply
    search_catalog -.->|candidates| pick_expert
    search_catalog -.->|none| fallback_reply
    snapshot --> ask_expert
    triage -.->|ambiguous| ask_which
    triage -.->|ask| snapshot
    triage -.->|onboard| onboard_item
```
