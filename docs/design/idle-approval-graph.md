# Resale: auto-tapping Muse approval sheets (shared subgraph)

The three places where "Muse asks for approval, Gideon verifies and taps" (publish, renew, reprice) used to each write the
reading order; now it is one subgraph (`idle/approvalflow.py`). Each only supplies a sheet object: `guard` (may it be tapped),
`claim` (persist "about to tap" first), `click`, and six result nodes.

## idle-muse-approval

<!-- flowgraph:idle-muse-approval -->
```mermaid
graph TD
    START --> guard
    allow --> END
    claim --> click
    click -.-> allow
    click -.-> deny
    click -.-> not_run
    click -.-> skip
    click -.-> unknown
    click -.->|none| vanished
    deny --> END
    guard -.->|blocked| END
    guard -.->|go| claim
    not_run --> END
    skip --> END
    unknown --> END
    vanished --> END
```

| Node | When |
| --- | --- |
| not_run | the executor definitely did nothing (no side effect) |
| unknown | result unknown, ⛔ no second tap |
| allow / deny | readback: allow / deny was tapped |
| vanished | no approval sheet on screen any more |
| skip | not recognized, not tapped |

- Users: `publish._PublishSheet`, `keepalive._AutoSheet`, `buyers._PriceSheet`. Each `click` decides its own exception handling.
- The subgraph runs in an empty context (`approvalflow.isolated`): the publish graph has PG checkpoints, and invoking a subgraph
  directly inside a node would inherit them, saving the sheet's dependency objects as state.
- The "over to Alex" card is only informational (he acts on the phone; no buttons, Gideon does not act), so the generic decision
  node `decidegraph` is not used.
