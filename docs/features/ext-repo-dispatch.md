+++
id = "ext-repo-dispatch"
title = "Dispatch into external repos (account pool / local_llm / public repo)"
summary = "Backlog expert with mode=external -> the dispatcher makes a worktree beside that repo's clone, Claude only (--agents injects the expert), the repo's own hooks / pre-push apply, verification checks its origin/main."
expert = "gideon-dev"
paths = ["src/gideon/dev/extrepo.py", "config/extrepos.toml"]
design = ["docs/design/ext-repo-dispatch.md"]
tests = ["tests/test_extrepo.py"]
+++
- Registry `config/extrepos.toml` (key `agent` = backlog expert); experts `gideon-accounts-dev` / `gideon-llm-dev` / `gideon-oss-dev` in `config/experts.toml` (`mode=external`, no capabilities / feature cards).
- The dispatcher branch is in `dispatch.py` (card `dispatch`): worktree from the repo's main clone, contract / setup-dev / push gate / dev-harness in-flight check, no self-heal, ⛔ never fast-forward the main clone; public repo needs 「Alex 同意推」 ("Alex agreed to push") in the item before dispatch.
- `backlog done` checks that repo inside the item's own worktree (`extrepo.done_gates`, `cli._ext_done_root`). The key is `agent`, not expert (regowner assigns ownership per entry). Non-empty `Relay.agents_json` → first and resumed rounds pass `--agents`.
- 「Alex 同意推」 inside a note merged by dedup (starting 「查重命中」, "dedup hit") is not authorization.
