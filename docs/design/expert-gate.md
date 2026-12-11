# Expert required-reading hard gate

> Design decision: knowledge cards are mandatory too -- an expert can't be used before it has read them. Logic in
> `src/gideon/dev/expertgate.py`, wired via `src/gideon/dev/hooks.py::bash_violation` (after the domain gate `domaingate.py`).

## Problem

The domain coordination gate (`docs/design/domain-gate.md`) decides "should this expert do this" -- same-domain operations always pass. It can't
see whether an expert acting in its own domain first read its responsibility boundaries and how the capability it is about to use works -- even
for its own write capabilities, first use can't rely on "roughly knowing". This gate closes that gap.

## The read pack

- **Index pack** = the generated `.claude/agents/<expert>.md` (`gen.expert_md`): responsibilities (owns/not_owns) + one-line summaries of
  knowledge + one pointer line per capability (the feature-card column, naming the card owning the capability's handler). The index is just a
  table of contents; details live in knowledge cards / feature cards / design docs, read as needed.
- **Capability usage doc** = the feature card owning the code file of the capability's `handler` -- the same card as "read the card before
  changing code" (`docs/dev/features.md`), no second system; `expertgate.capability_card(cap, cards)` maps the `handler` (e.g.
  `gideon.connectors.ha:entity_state`) to a module path (`src/gideon/connectors/ha.py`) and matches `features.cards_for`.

## Rules (`expertgate.violation(cmd, expert, session, *, reg=None, root=None)`)

Command shapes are recognized by **reusing** `domaingate.statements`/`capability_id`/`ssh_target`/`MACHINE_EXPERT` (one parser). If `expert` isn't
a `mode = "specialist"` expert registered in `config/experts.toml` -> the whole command passes -- the main session, `gideon` (daily butler,
`mode=daily`) and `gideon-dev` (dev session, `mode=development`) aren't governed here, for the same reason dev sessions are exempt from the domain
gate (on-device verification and deploy ops are `gideon-dev`'s job).

- `bin/gideon run <capability>`: requires having read the index pack; if the capability id exists and its handler has an owning feature card ->
  that card too. Regardless of whether the capability belongs to the calling session -- the domain gate already covers "don't touch others' write
  capabilities"; this gate additionally requires reading before touching, **including an expert's own capabilities** (e.g. `gideon-ha` calling its
  own `notify.owner_push`).
- `ssh <managed host>` (the hosts named in `domaingate.MACHINE_EXPERT`): requires having read the index pack; no usage-doc layer (ssh isn't a registered capability).

An index pack / usage doc that **doesn't exist on disk** (`gideon-dev gen` never ran, or the handler has no card yet) means "nothing to read" and
passes, rather than pretending to block -- the same style as the domain gate not blocking unregistered capabilities / unknown hosts. In the real
repo, `gen --check` (generated-file drift test) and `features.uncovered` (coverage lock) guarantee both exist for every registered expert /
capability; "missing passes" only matters in synthetic test fixtures (e.g. the `repo` fixture in `tests/test_rules.py` without `.claude/`).

## Which receipt counts as "read"

The same mechanism as `rules.py`/`features.py` (read cards before code): `rules.Receipts` (`.rules-gate/<session>.json`, recording sha256). Claude
fully reading `.claude/agents/<id>.md` or the feature card with the Read tool counts -- `hooks.py`'s `post-read` already covers every repo file.
Codex / Qwen (no `agent_type` in hook input, never judged as expert sessions, `docs/dev/agents.md`) and manual receipt top-ups use:

    bin/gideon-dev expert context --expert <id> [--capability <capability id>] [--session <sid>] [--list]
    bin/gideon-dev expert check   # size gate: status of the 7 experts

`expert context` and `gideon-dev context` (pre-code read pack) share the same `rules.Receipts` file without conflict.

## Size caps (in code; may only be split down, never raised)

| Constant | Initial | Governs |
| --- | --- | --- |
| `INDEX_MAX_BYTES` | 6000 | Expert index pack (`.claude/agents/<id>.md`) |
| `KNOWLEDGE_CARD_MAX_BYTES` | 1536 | A single knowledge card (`knowledge/<id>/*.md`) |
| `CAPABILITY_DOC_MAX_BYTES` | 4000 | A single capability usage doc (feature cards already have the generic `features.CARD_MAX_BYTES=3000`; this checks the expert-reading path) |
| `COMBINED_MAX_BYTES` | 8000 | "Index + one capability usage doc" combined (less than the sum, so it can be exceeded even when both are within their own caps) |

`expertgate.budget_problems(root)` only checks `mode = "specialist"` experts (`gideon`/`gideon-dev` have their own budgets: `hooks.INJECT_MAX_CHARS`
and the code read budget in `features.py`); `bin/gideon-dev expert check` runs it.

## gideon-dev's sync duty

A commit changing code owned by a `mode = "specialist"` expert (same ownership rule as `cards_without_docs`: changed code file -> matching card ->
the card's `expert`) must, **in the same commit**, change that expert's knowledge cards (`knowledge/<expert>/*.md`) or feature card (the card itself,
or a design doc in its `design`) -- `commitgate.knowledge_sync_problems`, escape hatch `Knowledge: n/a — <reason>` (logged to
`.git/gideon-gate-waivers.log` for dev-review; see the `commit-gate` card). Only the "code -> card -> expert" path counts; pure metadata changes to
capability / service registrations (no code, e.g. only `status` disabled -> enabled) aren't checked here -- their handlers / running code must be
covered by cards anyway (`features.uncovered`); a known, narrow gap, not a complete implementation.

## Limits

- The registry is read only for run / ssh segments; unreadable = block: `hook-gate-errors.md`.
- `violation` only knows the two command shapes `domaingate` recognizes; other call paths (e.g. importing executor functions directly) are invisible
  -- the same best-effort boundary as `domaingate`.
- Whether knowledge cards were read isn't checked -- they are read on demand, and whether the index summary suffices is the expert's call; this
  gate only blocks "never opened the index pack" and "never looked at the usage doc of the capability being used".
- `required()` doesn't require files that don't exist on disk, so an expert session deleting its own `.claude/agents/<id>.md` could dodge the gate.
  Closed by the main-session coordination gate: `.claude/agents/` is in `hooks.CODE_DIRS`, so non-dev sessions (including expert sessions) can't
  write / delete it (`docs/dev/agents.md`).
- `budget_problems` checks "index + one capability" only for the expert's own capabilities, while `required()`/`violation()` don't restrict
  capabilities to one's own (cross-domain read capabilities still require their usage doc; `domaingate` decides whether they may be called) --
  "own index + another expert's read capability doc" isn't covered by `expert check`. Measured combinations are well below the caps; low risk.

## Tests

`tests/test_expertgate.py`: pure functions (fake `Registry` + synthetic tmp files) covering required reading and allowance for index / usage docs,
no blocking when files don't exist, staying allowed for the rest of the session after one read, non-specialists (main session / `gideon` /
`gideon-dev`) ungoverned, ssh to managed / unmanaged hosts, each of the four size caps. Plus real end-to-end hooks (like the domain-gate group in
`test_rules.py`): a `gideon-ha` session calling its own write capability (`notify.owner_push`) without reading the index is blocked, allowed after
reading. `tests/test_commit_hygiene.py` adds real-git cases for `knowledge_sync_problems` (specialist code changed without syncing knowledge ->
blocked; synced -> allowed; `Knowledge: n/a` -> allowed). `tests/test_dev_tools.py`/`tests/test_experts.py` lock the capability -> feature-card
pointer column of `gen.expert_md`.
