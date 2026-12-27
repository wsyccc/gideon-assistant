+++
id = "registry"
title = "Registries (config/*.toml) and generated files"
summary = "Experts / capabilities / machines / identities are registered once in config/*.toml, validated by config.py; dev/gen.py generates .claude/agents and docs/generated."
expert = "gideon-dev"
paths = ["config/**", "src/gideon/config.py", "src/gideon/timeutil.py", "src/gideon/dev/gen.py"]
design = ["docs/dev/workflow.md"]
tests = ["tests/test_dev_tools.py"]
+++
- Capability lifecycle proposed -> disabled -> enabled; enabled requires `verified` real-hardware evidence and `runs_on` (validated in `config.py`).
- The single dev discipline is `docs/dev/dev-discipline.md` (the old `discipline` field was removed): `gen.DEV_SECTION` generates the same pointer into the agent file of every `mode=development|specialist` expert.
- Generated files `.claude/agents/`, `.agents/agents/` (agy; frontmatter tool list `gen._agy_tools`), `docs/generated/` and the gate table in AGENTS.md (card `gate-registry`) ⛔ are never hand-edited; run `bin/gideon-dev gen` after changes (the Claude post-edit hook does).
- Generated files embed no live knowledge-base content: the expert file's knowledge section only gives `knowledge list/recall` commands.
- Time zones are always IANA names (`timeutil.py`), never a current fixed offset.
- The full flow for a new capability: "an idea from chat to production" in `docs/dev/workflow.md`.
- Read-back window / wording fields of write capabilities: `executor-writeflow.md`.
- The capability table in expert index packs (`expert_md`) has a feature-card pointer column (`gen._capability_card_id`): the feature-card id
  owning the capability's `handler` module (same-name package first); `—` without a handler / card; see the `expert-gate` card.
- `config/env_registry.toml`: registry of new env keys / off-repo config (name, purpose, example, consequence if unset, manual steps), ⛔ not a `gen` output; `envreg.py` checks unregistered new keys before pushing, see the `push-gate` card.
- `Machine.dev_clone` (`config/machines.toml`): whether the machine has a Gideon dev clone, which decides whether `bin/gideon-dev fleet probe` probes it; separate from `probe_ports` (TCP reachability for `hosts.reachability`); see the `fleet` card.
- `Machine.usage_metrics` (`config/machines.toml`): the usage exporter collects this host's metrics over ssh (hosts.<id>), which also requires the `ssh` field; see the `ai-usage-exporter` card.
- Session identity reads only the expert registry `config.load_experts`; domain dev sessions can't change it or other people's registry entries (card `expert-dev`).
- Expert-name aliases: `Registry.resolve_expert` (ha / 「群晖」 (Synology) -> gideon-xxx; used by backlog.add, unknown names return the registry).
