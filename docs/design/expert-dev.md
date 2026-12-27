# Each expert owns its code (domain-expert development mode)

> Feature card `docs/features/expert-dev.md`; logic in `src/gideon/dev/devmode.py`; dev discipline `docs/dev/dev-discipline.md`.

## Why

Design decision: when an expert's domain needs new or changed functionality, that domain expert changes the code, and using it also dispatches
that expert; gideon-dev only handles general work. Previously `dispatch.agent_for` dispatched the item's expert only for kind=ops and gideon-dev
for everything else ("only it can write code"); domain experts had only Bash / Read / Grep / Glob, so a new HA feature meant gideon-dev consulting
a gideon-ha sub-agent and then writing it itself -- domain knowledge relayed second-hand. Hard requirement: a domain expert writing code reads
**exactly** what gideon-dev reads, nothing dropped, with a single written discipline.

## Division of work

| What changes | Who writes it |
| --- | --- |
| Code whose feature-card expert is a domain expert (HA connector, calendar writes, check-ins…) | That domain expert |
| Dispatcher, gates (hooks / commit / review / pre-push), runner, shared libraries, cross-domain changes | gideon-dev |
| Read-only investigation / ops (kind=ops) | The item's domain expert, no code (`dispatch-ops.md`) |

## Rules (all in code)

When a domain session adds or changes a capability in `config/capabilities.toml`, the entry's `expert` and every non-empty `handler` and `verify`
must belong to its domain. The coordination gate and dispatch landed-diff verification share this check. Module names map to repo paths the same
way as generated capability-usage pointers (Python package / file-type precedence), then feature-card `paths` are checked. Missing sources, no card
coverage, hitting another expert's card, links, re-exports or module-level rebinding are all blocked. The check imports nothing. Proposed
capabilities without an implementation may leave references empty. Deletions are judged by the entry's `expert`. Existing cross-domain entries
(e.g. `mcpgw.kill`) are maintained by gideon-dev.

1. **Who gets dispatched** (`devmode.agent_for_item`): attached cards = the item's `cards` + `feature` (only if it is a card id).
   - ops -> the item's expert.
   - Item expert is `mode=specialist`: no cards or all cards its own -> it; others' cards attached -> gideon-dev.
   - Item expert is gideon-dev / gideon (usually the default at creation): all attached cards belong to one domain expert -> that expert; else gideon-dev.
   - Unknown / unreadable cards -> gideon-dev.
   Without cards only the item's expert can be trusted -- rule 3 backstops by changed paths at write time.
2. **Who is a dev session** (`hooks.dev_expert_of`): `--agent gideon-dev` always; a domain expert session only when dispatch starts a
   **code-writing** (non-ops) session and sets `GIDEON_DEV_SESSION` = this session id. Hooks are child processes of claude and inherit this
   environment; an `export` inside the session can't reach them. `bin/gideon-dev ask <expert>` and ops sessions lack the marker and stay blocked
   from code dirs by the coordination gate. Sub-agents still use only the parent's recorded role (`.rules-gate/roles/<session>`), ⛔ never their
   own claim. "Which expert, is it a specialist" reads only the expert registry (`C.load_experts`): broken capability / machine registries don't
   change identity. Type errors in registry fields (valid TOML) in the domain gate / reading gate no longer bubble up to the hook entry and fail
   open past the write gate (`domain-gate.md`): dispatched dev sessions are still blocked from writing gate files.
3. **Which files a domain dev session may change** (`devmode.foreign_files`, wired into `hooks.coord_gate`): **every in-repo write target** -> the
   matching feature cards (`paths`, or listed in the card's `tests`) -> the card's expert. Matching cards none of which are its own -> blocked, with a
   pointer to `backlog add --expert <owner> --auto`; new files without card coverage pass (the feature-card gate forces a card with its own expert);
   `.claude/agents/` are gen outputs and always blocked (prevents deleting one's own index pack to dodge the expert reading gate). Some config under
   `config/` belongs to a specific card (e.g. `config/selfheal_declarations.toml` to dispatch), but the fallback `registry` card (`config/**`)
   doesn't count under config/ (`SHARED_CARDS`) -- capabilities / notify / services are shared registries checked per entry, only own entries
   allowed; the expert registry `experts.toml` is hard-wired to gideon-dev (see "registries" in `expert-dev-gate-files.md`); unrecognized shell
   write targets (`BASH_UNKNOWN_REL`) -> ownership undecidable, domain sessions always blocked (gideon-dev still allowed). A whole directory as
   target (`mv config x`) is judged by the paths of every card inside it (`devmode.dir_owners`); registry doesn't count only under config/, and the
   code it owns (`src/gideon/config.py` etc.) still belongs to gideon-dev. `docs/` only passes the rules write gate (`FREE_DIRS`, cards don't
   count), except gate files inside it.
   Shared registries are also recognized via the real files under `C.config_dir()` (`devmode.registry_targets`, by resolved path and inode, even
   outside the repo). Shell wildcards are expanded with a scan cap; cross-directory braces, recursive wildcards and incomplete scans need literal paths.
3a. **Ownership of the gates' own files is hard-wired to gideon-dev regardless of cards**: hook configs / rules / git hooks / gate cards and the
   code they own / pytest config; broken cards fail closed; wildcards and git subcommands are recognized. Rules and boundaries:
   `docs/design/expert-dev-gate-files.md`.
3b. **Out-of-session backstop**: write forms hooks can't recognize (script files, pushes from another clone) are covered by dispatch verification:
   the net diff landed on origin/main after a domain dev session starts is run through the same `foreign_files` using the card versions at start;
   not its own / undecidable -> blocked and handed to the main session. See `expert-dev-landcheck.md`.
4. **All other gates are the same for everyone**: the rules write gate (`rules.required_for`), feature-card read budget, commit gate, dev-review,
   pre-push and forbidden-command / shell discipline gates never look at session identity -- for the same change set, the required reading is the
   same whether dispatched to a domain expert or gideon-dev (locked by `tests/test_devmode.py`). The domain coordination gate / expert reading gate
   still govern domain expert sessions (on-device verification only within their own domain).
5. **Tools**: domain experts have `tools = "*"` (they need Edit / Write); everyday consults (`ask`) are narrowed by `--tools`; ops / ask sessions
   writing code dirs are blocked by the coordination gate.

## One discipline

- `docs/dev/dev-discipline.md`: required reading, closing discipline, machine gates. The old `discipline` field on the gideon-dev entry in
  `experts.toml` was removed (`config.Expert` no longer has it).
- `gen.DEV_SECTION`: the same pointer section at the end of `.claude/agents/<id>.md` for every code-writing expert (`mode=development|specialist`);
  index packs have a 6.6 KB cap (`expertgate.INDEX_MAX_BYTES`), so only a pointer. Not generated for gideon (daily butler), which keeps "new
  capabilities go to gideon-dev".
- `dispatch.PROMPT`: identical for gideon-dev and domain experts except "you are {agent}" and `DOMAIN_STEP` (gideon-dev: may consult domain-expert
  sub-agents; domain experts: change only their own domain, split off shared code). Step 1 requires reading the dev discipline first.
- Knowledge receipts: `dispatch.knowledge_expert` -- written by a domain expert -> `knowledge/<it>/`; done by gideon-dev -> the item's expert (unchanged).

## Ownership audit and measurements

Every card's and capability's `expert` was audited; results and measurements in progress.md.
