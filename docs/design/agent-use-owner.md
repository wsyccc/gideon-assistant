# Agent call-site registry: who may edit (ownership by each entry's file)

> Companion to `agent-use-registry.md` (what is registered, the two machine gates, the order gate) and `expert-dev-gate-files.md` (shared registries checked per entry).

Problem: `config/agent_uses.toml` / `config/chain_exceptions.toml` belonged wholesale to the agent-use-registry card (gideon-dev), and
`tests/test_agent_uses.py` hard-coded every call site (including domain files). A domain session adding a `run_agent` call site must
register it **in the same commit** (unregistered = red, registered first = stale = red), yet all three places were blocked by the domain
dev gate and couldn't be split off to gideon-dev.

- **Entry ownership = the entry's `file` -> feature card -> expert** (`regowner.FILE_OWNED` + `devmode.file_entry_owners`, per entry like the
  other shared registries, see "registries" in `docs/design/expert-dev-gate-files.md`): a domain dev session may only add / change / delete
  entries whose file it owns via Edit / Write; entries for others' files, files without card coverage, unclean paths (`..` / `./` /
  absolute), gate files / shared code are blocked; self-declared expert / owner in an entry doesn't count; whole-table cards (including
  overlapping cards a domain session adds itself) don't count; shell writes whose content can't be seen are blocked.
- **chain_exceptions only opens `cloud_first`**: `qwen_first` entries (direct Qwen for Gideon's tool loop) belong to gideon-dev; changing one's
  own cloud_first to another kind is blocked. `approved` is checked by code: "Alex", a real date YYYY-MM-DD (not in the future), a quote in
  「…」 (>= 4 non-space chars) and a scope (「只用在 / 只用于」, "only used in") (`chainuse.approved_problem`); code checks only the format; whether the quote is
  genuine is up to dev-review and the owner.
- Hardening from review rounds:
  - Duplicate ids are red in both tables; a commit `Agent-Use: <id>` matching several entries is blocked (a later entry used to silently
    shadow an earlier one); the commit gate no longer counts cloud_first registrations as "direct Qwen registered".
  - The scope after 「只用在」 needs >= 2 chars; the date is the one right after Alex; dates / scope count only outside the 「…」 quote; scope
    boundaries include full-width commas / semicolons / parentheses, and a half-width period only when followed by whitespace.
  - Any newly appearing degraded order (absent in HEAD) must match a registered chain -- unregistered, registered plus another, or deleting the
    registration and changing the order in the same commit are all blocked (one order exception per file).
  - The commit gate drops the "code has it, registry doesn't" problems via `problems(unregistered=False)`, ⛔ not by filtering message text.
  - Only `[[use]]` / `[[exception]]` are judged by file; other top-level tables (a misspelled `[[usee]]`) belong to gideon-dev.
  - `removed_registration_problems`: removing a registration while the staged file still calls an agent / direct Qwen / a degraded order ->
    rejected; compared by (file, category) (qwen_first -> cloud_first = direct registration withdrawn); entries without an id don't count;
    renamed files use the new path; legacy path-recognized files are exempt only on the agent_uses side.
- **Known call sites hard-code only gideon-dev's** (`tests/test_agent_uses.py::KNOWN_DEV`): files whose cards include a domain expert are covered
  by registry reconciliation (`test_real_registry_has_no_problems`) and `test_domain_call_sites_are_found_and_registered`;
  `test_known_call_sites_do_not_hardcode_domain_files` prevents regressions. Call shapes (direct / alias / module prefix / default-argument
  injection) are locked in text cases of `call_sites_in_text`.
- The Agent-Use trailer, field lengths, stale entries and the order gate are unchanged (same for everyone).

## Implementation

- `src/gideon/dev/regowner.py`: `FILE_OWNED`, `plain_rel`, `file_owner_fn`; `check(..., file_owners=)` without file_owners = undecidable -> no entry recognized (block).
- `src/gideon/dev/devmode.py`: `_shared_skip` ignores whole-table cards -> `_entry_hits` judges per entry; `file_entry_owners`; `foreign_message` explains "judged by file, only cloud_first open".
- `src/gideon/dev/chainuse.py::approved_problem`: code check of the cloud_first approval.
- Tests: `tests/test_devmode.py` (`test_regowner_agent_uses_entries_follow_file_owner`, `test_regowner_chain_exceptions_only_cloud_first_follows_file`,
  `test_foreign_files_agent_use_registry_*`, `test_domain_dev_session_agent_use_registry_end_to_end`),
  `tests/test_chainuse.py::test_cloud_first_approved_needs_alex_quote`, `tests/test_agent_uses.py` (the `KNOWN_DEV` tests).

## Out of scope

- A domain session adding an overlapping card of its own to claim someone else's code (a hole in cards themselves).
- Dispatch verification of ownership on the landed diff: `docs/design/expert-dev-landcheck.md`.
