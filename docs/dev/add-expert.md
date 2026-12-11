# Adding an expert (full procedure)

Design decision: every feature must have an owning expert; if none fits, add one. A later addition made the
"capability catalog" step mandatory (a collector had been forgotten, so when the owner asked "who can do this" the
catalog didn't contain the expert at all). Five steps; missing any one is blocked by a hard gate (see the end).

Step 2 of "an idea from chat to production" in `docs/dev/workflow.md` first checks for a suitable existing expert (`owns`
in `config/experts.toml`); only when none fits (usually a whole new data domain, e.g. a photo-backup feature that had
been misfiled under `gideon-calendar`) do you follow the five steps below.

## 1. Decide ownership

Which "who decides this" behaviour the expert owns (this also decides who writes the code: domain code is written by
the domain expert and the feature card's expert names it, see `docs/design/expert-dev.md`). Define `id`
(`gideon-<domain>`), `title`, a one-sentence `summary`, and most importantly **both `owns` and `not_owns`** (`not_owns`
conventionally lists "implementation (gideon-dev)" so the expert session doesn't change code itself). Reserve an
`[[expert]]` slot in `config/experts.toml` first.

## 2. Survey every capability in the official docs

This feeds the capability catalog (`catalog`, next step): **all** capabilities the domain's official / vendor docs
support, not just the small set Gideon already uses. Prefer machine-readable full sources (e.g. HA's
`homeassistant/generated/integrations.json`); otherwise fall back to a hand-written table but **state the source URL and
why there is no full source** -- ⛔ never invent data; if it can't be complete, say "hand-listed, limited coverage". This
decides what goes into the `available`/`unsupported` side of the step-3 collector.

## 3. Collector (mandatory hard-gate step)

Feed what step 2 found + what Gideon already runs in this domain (capabilities with `expert=<id>` in
`config/capabilities.toml`, or scheduled services with `owner=<id>` in `config/services.toml` -- depending on whether
the domain's behaviour is capabilities called via `bin/gideon run` or resident jobs) into
`src/gideon/dev/catalog_collect.py`:

1. Add a line to `PREFIX`: `"gideon-<domain>": "<slug>:"`.
2. Write `collect_<domain>(*, registry=None, ...) -> list[CatalogItem]`: `enabled` from the sources above;
   `available`/`unsupported` from step 2 (fetch machine-readable sources directly, cite sources for hand lists). All
   external dependencies (HTTP / `ctx.run` / file paths) must be injectable -- tests use fakes; real defaults are wired
   only in `refresh()`.
3. Add an `elif expert == "gideon-<domain>": items = collect_<domain>(...)` branch to `refresh(expert, db, *, ctx=None)`
   (⛔ don't forget -- otherwise it falls into the final `else` and the expert's items are attributed to another expert).
4. Tests (`tests/test_catalog_collect.py`): fake data covering `enabled`/`available`/`unsupported`, and `refresh()`
   dispatching to the right `collect_<domain>`.
5. **Run it for real**: `bin/gideon-dev catalog refresh --expert gideon-<domain>` writes the real DB, then
   `bin/gideon-dev catalog status` writes the in-repo snapshot `docs/generated/catalog-status.json` (the step-5 gate
   reads this, not the live DB); commit the new snapshot. Add a row to the expert table in
   `docs/design/catalog-collectors.md` (source + where `available`/`configured` come from).

## 4. Generated md / knowledge directory / feature card

1. `bin/gideon-dev gen` generates `.claude/agents/<id>.md` (⛔ never hand-edit generated files).
2. Create at least one knowledge card under `knowledge/<id>/` (`bin/gideon-dev knowledge add --expert <id> ...`), even
   if it only records a current fact -- the directory must be committable (git ignores empty directories).
3. Attach at least one `docs/features/*.md` card to this expert (new, or change an existing card's `expert`).
4. Point the real capabilities' / services' `expert` / `owner` at it.

## 5. Hard gates (all must pass; each gap has a specific error)

| What | Check | Command |
| --- | --- | --- |
| Both `owns`/`not_owns` present | `tests/test_experts.py::test_every_expert_has_owns_and_not_owns` | — |
| `.claude/agents/<id>.md` in sync with `experts.toml` | `tests/test_experts.py::test_every_expert_has_an_agent_file` | `bin/gideon-dev gen --check` |
| At least one card under `knowledge/<id>/` | `tests/test_experts.py::test_every_expert_has_a_knowledge_dir` | — |
| At least one feature card's `expert` points here | `tests/test_experts.py::test_every_expert_owns_at_least_one_feature_card` | `bin/gideon-dev features check` |
| **Collector registered + catalog items > 0 + checked within `MAX_STALE_DAYS` days** (only `mode=specialist`) | `catalog_collect.coverage_problems`, `tests/test_experts.py::test_every_specialist_expert_has_a_catalog_collector_registered` + `test_real_catalog_coverage_has_no_problems` | `bin/gideon-dev expert check` |
| Size caps (index pack / knowledge cards / capability usage docs, only `mode=specialist`) | `expertgate.budget_problems` | `bin/gideon-dev expert check` |
| `expert`/`owner` registered (checked when `capabilities.toml`/`services.toml`/feature cards change) | `commitgate.expert_ownership_problems`, see the `commit-gate` card | Checked automatically on commit |

The size caps (`INDEX_MAX_BYTES`/`KNOWLEDGE_CARD_MAX_BYTES`/`CAPABILITY_DOC_MAX_BYTES`/`COMBINED_MAX_BYTES`/
`MAX_STALE_DAYS`) are hard-coded (`expertgate.py`/`catalog_collect.py`) and may only be tightened, never raised; when
exceeded, split knowledge into smaller cards; when stale, actually run `catalog refresh` + `catalog status` rather than
fudging the constants.

An expert session may not perform domain operations before reading its own index pack; see `docs/design/expert-gate.md`.
