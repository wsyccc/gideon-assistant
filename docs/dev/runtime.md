# Python runtime (identical on all three machines)

- Version: `.python-version` (currently 3.15.1), kept in sync with pyproject `requires-python`. All three machines install it with **pyenv**.
- Environment: in-repo `.venv` (gitignored), created by `bin/gideon-venv ensure`, installing `requirements-dev.txt` (pytest, pytest-timeout) and `requirements-runtime.txt` (dependencies of resident services under services/: psutil, lark-oapi, and `local-llm` (the Qwen client, pinned by git tag)). Apart from the Qwen client, the Gideon core has no third-party dependencies.
- The only interpreter entry point is `bin/gideon-python`. Resolution order `GIDEON_PYTHON` -> `.venv/bin/python`; a wrong or missing version exits 3 with a fix; inside a git worktree (dispatch creates them outside the repo, `.git` is a file) without its own `.venv` it uses the main worktree's; ⛔ never falls back to PATH (non-interactive ssh on Rusty has 3.9 on PATH).
- `bin/gideon`, `bin/gideon-dev`, `githooks/pre-push` and cron / launchd all go through it. Exception: remote `src/gideon/node/` scripts run on the target machine's own python3 (Synology 3.8).

- Two separate dependency environments (not installed in the repo `.venv`): face (3.13, `docs/design/face-id.md`) and voice engine (also 3.15, on friday's external disk, `docs/design/voice-engine.md`). Each is for its own packages only, locked by tests.

## New machine / new clone

```bash
git clone https://github.com/wsyccc/gideon-assistant.git ~/Personal/Gideon && cd ~/Personal/Gideon
bin/bootstrap --host <mac|rusty|server|friday>   # writes the machine identity, installs git hooks, builds .venv (pyenv installs 3.15)
bin/gideon-dev deploy apply                      # installs the scheduled jobs this machine should run
```

## Upgrading Python

Change `.python-version` and pyproject -> on every machine `git pull && bin/gideon-venv ensure` (a version change rebuilds .venv) -> full test suite -> `deploy apply` (commands unchanged, the interpreter switches automatically).
If pyenv is too old to know the new version: mac `brew upgrade pyenv`; Linux `git -C ~/.pyenv pull`.

## Status (2026-10-27)

| Machine | pyenv | Python | .venv |
| --- | --- | --- | --- |
| MacBook | 2.8.10 (brew) | 3.15.0 -> 3.15.1 pending (offline) | to rebuild |
| Rusty | brew 2.8.14 | 3.15.1 | ready (rebuilt 2026-10-27) |
| server | ~/.pyenv (git) | 3.15.1 | ready (rebuilt 2026-10-27) |
