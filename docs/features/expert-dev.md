+++
id = "expert-dev"
title = "Each expert owns its code (domain-expert development mode)"
summary = "Domain experts change / add code in their own domain: dispatch picks the session by the item's expert + attached feature-card ownership (agent_for); a domain dev session may only write code whose feature-card expert is itself; discipline and required reading are the same as gideon-dev's."
expert = "gideon-dev"
paths = ["src/gideon/dev/devmode.py", "src/gideon/dev/regowner.py", "src/gideon/dev/landcheck.py"]
design = ["docs/design/expert-dev.md", "docs/design/expert-dev-gate-files.md", "docs/design/bash-copy-carried.md", "docs/design/expert-dev-landcheck.md", "docs/dev/dev-discipline.md"]
tests = ["tests/test_devmode.py", "tests/test_landcheck.py"]
+++
- Who gets it (`devmode.agent_for_item`; `dispatch.agent_for` just forwards): ops -> the item's expert; a domain expert's item whose attached cards all belong to it -> it;
  expert left at the default gideon-dev but all attached cards belong to one domain expert -> that expert; cross-domain / shared code / unrecognized cards -> gideon-dev.
- Dev-session identity (`hooks.dev_expert_of`): gideon-dev always; a domain expert needs `GIDEON_DEV_SESSION` set by dispatch = this session id
  (`devmode.is_domain_dev`); ask / ops sessions don't have it and are blocked by the coordination gate as before.
- The coordination gate (`hooks.coord_gate`) checks a domain session's write targets against feature-card `paths` and `tests`. Directory exceptions: `expert-dev.md`.
- Registries: `experts.toml` belongs to gideon-dev (`IDENTITY_FILES`) and identity is read only from it; shared tables whose entries carry expert / owner
  only allow the session's own entries (`regowner`); a capability's handler and verify must also belong to the domain.
- Ownership of the gates' own files is hard-wired to gideon-dev regardless of cards: (1) cards are not consulted for `devmode.is_gate`; (2) `card_gate` (paths governed by `GATE_CARDS`);
  unreadable cards / missing hard-gate cards still block; details in `expert-dev-gate-files.md`.
- Out-of-session backstop (`landcheck.py`): dispatch verification re-judges the net diff landed by a domain session against the card versions at start; anything not its own -> blocked and handed to the main session.
- The rules write gate / commit gate / review / pre-push never look at identity: for the same change, the required-reading set is identical whoever it is dispatched to (locked by tests).
- The single dev discipline is `docs/dev/dev-discipline.md`; `gen.DEV_SECTION` generates the same pointer section into every code-writing expert md
  (`mode=development|specialist`); `dispatch.PROMPT` is identical for everyone except `DOMAIN_STEP`.
- Who owns knowledge receipts: `dispatch.knowledge_expert` (written by a domain expert -> that expert).
