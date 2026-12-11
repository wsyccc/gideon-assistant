# Elsa asks an expert

`ask_expert` is one of Elsa's tools: when a question goes beyond her own tools (HA alerts / NAS / router / hosts /
containers), she uses `gideon.agents.runner` in two steps to have a domain expert look it up read-only:

1. The expert picks what to query from **its own registered, enabled read capabilities** (JSON, validated in code:
   anything not owned by that expert or not a read is dropped; at most 4);
2. Code collects the evidence through the executor (`bot.run_read`), and the expert answers from the evidence plus
   its knowledge (240 s). The expert session itself has no executor access, so code does the collection.

Boundaries: only people with `can_invoke`; experts limited to mode=specialist (gideon-dev / gideon rejected); an
answer claiming a write was performed is judged failed; writes still go through ConfirmGate. Expert-name aliases
are normalised by `Registry.resolve_expert` (ha → gideon-ha), shared with `backlog.add`; unrecognised names go back
to the registry for the model to choose. Capability-gap planning no longer builds separate capabilities for
"things an expert can already read".

## Build vs. buy

Reuses the in-repo `gideon.agents.runner` and expert definitions (`.claude/agents/<id>.md`): no new dependency, no
cost. External agent-orchestration frameworks are too heavy for this and are not used.
