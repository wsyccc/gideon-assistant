+++
id = "rules-gate"
title = "Rules write gate and hooks for four CLIs"
summary = "Before writing repo files you must have read AGENTS / REVIEW_GUIDE / applicable rules / matching feature cards; Claude, Codex, Qwen and agy share the entry bin/gideon-dev hook, including the forbidden-command gate, main-session coordination gate and domain coordination gate."
expert = "gideon-dev"
paths = ["src/gideon/dev/rules.py", "src/gideon/dev/hooks.py", "src/gideon/dev/hookrecovery.py", "src/gideon/dev/bashwrite.py", "src/gideon/dev/denyledger.py", "src/gideon/dev/machinegate.py", "src/gideon/dev/domaingate.py", "src/gideon/dev/mainsession.py", "rules/**", ".claude/settings.json", ".codex/hooks.json", ".qwen/settings.json"]
design = ["docs/dev/agents.md", "docs/design/deny-ledger.md", "docs/design/machine-gate.md", "docs/design/domain-gate.md"]
tests = ["tests/test_rules.py", "tests/test_denyledger.py", "tests/test_mainsession.py"]
+++
- The single required list: `rules.required_for` (global/path rules + feature cards; open backlog items on a card are only a hint); receipts in `.rules-gate/<session>.json` record sha256.
- The `calib-gate` read gate passes the stdin text already read by `hooks.main` to `poolpick.calib_gate_run` (reading again gives an empty string, which would always allow).
- Events: `pre-write` / `pre-bash` / `calib-gate` (Claude; estimate-read gate, non-zero halved), `codex-pre`, `qwen-pre`, `post-read`, `post-edit`; agy: `agy-hooks` card.
- Shell write targets: `bashwrite.py`; unrecognized in-repo writes are blocked with a hint (`hooks.UNKNOWN_HINT`); cp/mv/git/link sources: `bash-copy-contents.md`.
- Main-session writes to code dirs are blocked and pointed to dispatch; Codex/Qwen are judged as the main session, dispatch recognizes dev credentials (`codex-dev` card); domain dev checks paths and registry ownership (`expert-dev` card).
- Ordinary hook exceptions log to `.rules-gate/errors.log`; import syntax errors go through `hookrecovery`, allowing diagnosis and wrap-up commands. Broken rule/card formats fail closed. Deny ledger (`denyledger.py`): the 3rd block by the same gate says stop, the 5th files a backlog item.
- Non-dev-machine write gate (`machinegate.py`, escape hatch `GIDEON_ALLOW_REPO_WRITE_ON_NONDEV`); domain coordination gate (`domaingate.py`, points to `ask <expert>`); main-session privileges (`mainsession.py`, `docs/design/main-session.md`).
- After `pre-write` allows a write, historical pitfalls are injected (`findings` card); Stop is wired to the browser close-out gate (`headless-gate` card).
- Receipts: a required doc just written by the write tool counts as read (cards; AGENTS / REVIEW_GUIDE and rules/ only if the then-current version was read before writing); a Read from line 1 without limit counts as a full read.
- All gates are registered in `config/gates.toml` (`gate-registry` card); register a new gate first.
