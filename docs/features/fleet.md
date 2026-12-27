+++
id = "fleet"
title = "fleet: machine capability snapshot"
summary = "Probes python/venv/psql/adb/claude/codex (+ codex hook trust) and ssh reachability on the three dev_clone machines in machines.toml and writes an in-repo snapshot to check before writing code."
expert = "gideon-dev"
paths = ["src/gideon/dev/fleet.py"]
design = ["docs/design/fleet.md"]
tests = ["tests/test_fleet.py"]
+++
- `bin/gideon-dev fleet probe`: probes this host locally and other `dev_clone` machines only if they have an `ssh` field (`subprocess.run`
  of `ssh -o BatchMode=yes ...` or local `bash -c`, one script from `fleet.build_script`), **merging per machine** into the in-repo snapshot
  `docs/generated/fleet-capabilities.json` (unreachable machines kept as is, ⛔ no full overwrite — the mac has no fixed
  address, so probes from server/rusty can never reach it).
- `bin/gideon-dev fleet show`: print only, no probing.
- The venv criterion reuses each machine's `bin/gideon-venv check` (run at the uniform `~/Personal/Gideon` path), ⛔ no duplicate
  check; if the `gideon-venv check` output format changes, check whether `fleet.parse_fields` must follow.
- `fleet.problems(root)` is the drift-test criterion: the snapshot's machine set must equal the `dev_clone` set in `machines.toml`, and
  each record's fields must match the code schema (`fleet._empty_entry` / `fleet.CAP_KEYS`).
- `config.Machine.dev_clone` (`config/machines.toml`): whether the machine has a Gideon dev clone, deciding whether
  `fleet probe` probes it; distinct from `probe_ports` (TCP reachability used by `hosts.reachability`).
- `codex_hooks` (schema 2): probed only with codex installed, via `codex-hooks oneline` (see card `codex-hook-trust`);
  anything but `trusted`/`none`/empty → `render()` appends a fix pointer — that is how "deploy check finds untrusted machines".
- `codex_session_hooks` (schema 3): state read back after trusting the hooks in the dispatch session dir (its own
  CODEX_HOME) (`codex-hooks oneline --session`); old snapshots without the key get an empty string (`ADDED_KEYS`), not dropped.
