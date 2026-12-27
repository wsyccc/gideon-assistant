# Automatic split of one-line requests

Goal: when the owner says only "add xxx to HA", any agent should split it the same way without a human
deciding. Previously a coordinating session split such a request by hand into a code change
(`services/ai_usage_exporter` exporting CPU temperature, `kind=feature`, `gideon-dev`) and a config change
(HA dashboard `ai_usage_rest.yaml` sensors, `kind=ops`, `gideon-ha`), linked only by a note saying "wait
for the gideon-dev item to land". The rule lived nowhere in code, so the next session might split
differently and would not know to wait.

## Two problems to solve

1. **The split rule is code, not "remember to do it this way"**: a one-line request -> does it need a change
   to Gideon's own code/services (`kind=feature`, always `gideon-dev`), and/or to the target system's own
   configuration (`kind=ops`, dispatched to the owning domain expert)? If both, create two items with an
   explicit order.
2. **Items need real dependencies**, not accidental ordering or a prose reminder in notes:
   `Item.depends_on` (`backlog.py`, migration `backlog_sql/0005_backlog_depends_on.sql`) stores the ids an
   item depends on; `dispatch.next_item` skips items whose dependencies are not `done`, and when a
   dependency is `blocked`/`dropped` it marks this item `blocked` too, naming the dependency and its state.

## Ownership is decided in code; the model does two things (`src/gideon/dev/intake.py`)

**Where candidate experts come from**: `gateway.say.candidate_experts(db, text)` — the same code as the
`bin/gideon say` router (capability-catalog search: `catalog.CatalogDb.search` + `catalog_aliases` Chinese
alias expansion + n-gram recall). Do not reinvent ownership. The model's `expert` must be in that set;
outside / `none` counts as no choice (`intake._route`, same pattern as `say.route`). `backlog.validate` adds
a second floor: a `kind=ops` `expert` must be a `mode=specialist` expert in `config/experts.toml`. Both
checks must pass before anything is written.

**The model** (`gideon.agents.runner.run_agent`, registered as `intake-split` in `config/agent_uses.toml`)
**only answers**:
1. Is a `kind=feature` item needed, and is a `kind=ops` item needed (and which candidate expert, or `none`)?
   This needs semantic understanding; no keyword rule can enumerate it.
2. How to word each item's title and acceptance criteria.

Structure enforced by code (invalid model output rejects the whole split; never guess):
- A `kind=feature` item's `expert` is always `gideon-dev`.
- A `kind=ops` item's `expert` must be a candidate id.
- Both needed -> the ops item gets `depends_on=[feature id]` (code must land before there is anything to
  configure; the order is fixed by code).
- Both items' `notes` ("owned by xxx; the code change is gideon-dev's job", "wait for the gideon-dev item
  (id) to land") are assembled by code, not the model; model wording is used only for titles and
  acceptance criteria.
- Model unavailable (all three tiers failed) / expert outside candidates / missing title / neither item
  needed -> nothing is written and the problem is reported (`IntakeResult.ok=False`).

## How the main session uses it

`hooks.coord_message` (the main-session coordination gate message) and "main session only coordinates" in
`docs/dev/agents.md` point one-line "add xxx" requests at `bin/gideon-dev backlog intake '<request>'`, so the
main session no longer decides how many items to open or who owns them. If intake cannot decide, it reports
the candidates, what the model returned and why nothing was written; manual `backlog add` remains as the
fallback for those cases.

## Known limits

- Both items go through the item-creation duplicate check (`backlog-dedup.md`): if an open item already covers it, a note is added and the old id reported, ⛔ without changing its auto-dispatch switch.
  The code-change item ⛔ is never merged into another expert's item.
- With an empty candidate set (the request touches no domain capability, e.g. a pure Gideon tooling change)
  `needs_ops` can only be `false` — the model has no way to invent an expert. Deliberate: better a single
  `kind=feature` item than a config task for a domain that does not exist.
- Only one level of dependency (`feature -> ops`). `Item.depends_on` is a list and code imposes no depth
  limit, but `intake()` produces at most two items and one dependency.
- `intake()` does not dispatch; it only creates items (which enter `dispatch queue`). Dispatch and
  verification belong to `dispatch.py` (see the `dispatch` card). The two writes are not one transaction:
  both are created with `auto=False` and flipped to `auto=True` together only after both exist. Otherwise a
  concurrent `dispatch tick` could pick up the first item while the second is missing or failed, so the
  caller would see a failed split while half of it is already running. If the flip itself fails (rare),
  the created ids are reported as-is.
