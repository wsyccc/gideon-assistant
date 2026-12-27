# Machine capability snapshot (fleet)

> Feature card `docs/features/fleet.md`; code `src/gideon/dev/fleet.py`; placement overview `docs/dev/placement.md`.

## Why

Design decision: copy dev-harness's "fleet-capabilities" hard rule. `docs/dev/placement.md` says what the "three machines"
(mac / rusty / server, each with a `~/Personal/Gideon` clone) can run was kept in memory — before this feature nobody knew
Rusty's `.venv` was missing dependencies (`bin/gideon-venv check` reports missing test / runtime deps), and dispatching code there meant
ssh-ing in by hand first. `bin/gideon-dev fleet probe` turns that into "probe once for real, write it into the repo, just look next time".

## What is probed, and where

- **Scope**: machines with `dev_clone = true` in `config/machines.toml` (currently mac / rusty / server — the three with
  "each clone at `~/Personal/Gideon`" in placement.md). Other machines (nas / ha / ubuntu4 / unraid / friday)
  are out of scope; their reachability belongs to `hosts.reachability` (`src/gideon/connectors/hosts.py`).
- **Capabilities**: `python` (`command -v python3` checks presence first; present → the `python3 --version` string verbatim, absent → `null`;
  ⛔ the output of `python3 --version 2>&1` can't be used directly — when the command is missing the shell's error text is non-empty and would be
  mistaken for "python present, version unreadable"; adversarial review caught this), `venv` (reuses each machine's existing `bin/gideon-venv check`
  at the uniform `~/Personal/Gideon` path, ⛔ no duplicate check), `psql` / `adb` / `claude` / `codex` (on PATH via `command -v`), `initdb` (does
  the machine have PG **server** binaries — all of `initdb`/`pg_ctl`/`postgres`; a psql client alone doesn't count. They
  are usually off PATH (Debian packages put them in `/usr/lib/postgresql/<ver>/bin`), so candidate dirs are searched, the same kind of places as
  `tests/pgtmp.py::NEEDED`/`find_bin` — change both together. Real incident: server had
  `psql` on PATH (from `postgresql-client`) but no server binaries; the `pg_cluster` fixture in `tests/pgtmp.py` silently
  `pytest.skip`ped, PG tests never really ran on server, and a broken migration reached origin/main green).
- **How**: this host (matched by `hostid.host_id()`) runs the probe script locally; other dev_clone machines are attempted only if
  `machines.toml` has an `ssh` field, with a real `ssh -o BatchMode=yes -o ConnectTimeout=10 <alias> <script>`
  (the shell produced by `fleet.build_script`; one round trip returns everything, not one connection per item).
- **`codex_hooks`** (schema 2): probed only if `codex` is installed; the script calls the local `bin/gideon-dev codex-hooks
  oneline` (criteria in `docs/features/codex-hook-trust.md`); value `trusted` / `untrusted` / `modified` /
  `mixed:…` / `error:…` / `none` (no hooks registered) / empty (codex not installed). Anything but `trusted`/`none`/empty →
  `render()` appends a "Codex does not trust this repo's hooks" fix pointer — that is how "deploy check finds untrusted
  machines"; the motivation is that `codex exec` silently skips untrusted hooks without error or block (observed on server / rusty).
- **`codex_session_hooks`** (schema 3): the previous item only looks at the default `~/.codex`; dispatched sessions have their own CODEX_HOME and trust follows the
  directory. This one calls `codex-hooks oneline --session`: builds a one-off session dir the way dispatch does, trusts and reads back, deletes it after probing; value `trusted` /
  `mixed:…` / `missing:PreToolUse` / `error:…` / empty (codex not installed, or that machine still runs old code). Anything but `trusted`/empty → `render()` reports
  "dispatch will not start codex". Each session probe question takes 10s, so the total ssh subprocess timeout is widened to the worst case `SSH_TIMEOUT + 105`. When an old snapshot lacks only this key, `load_snapshot` fills an empty string (`ADDED_KEYS`), ⛔ never dropping the whole unreachable mac entry.

## The machines can't always ssh to each other — merge per machine, never overwrite everything

The mac has no fixed IP (stops when the lid closes, DHCP), so its `ssh` in `machines.toml` is empty — a `fleet probe` started on server or rusty
**can't reach** the mac; that's the real topology, not a defect (on server, `ssh mac` gives
`Could not resolve hostname`). So `probe_fleet` only updates "itself" + "machines actually reached this time"; unreachable machines
or those without an `ssh` alias keep their last result (`last_probe_ok` set False / unchanged, ⛔ never overwritten with "no data" or
invented). The mac entry is refreshed only when someone runs `fleet probe` on the mac itself — by design: whoever has a dev session on
a machine runs it in passing, and the snapshot fills itself in.

## Snapshot format (`docs/generated/fleet-capabilities.json`, generated, ⛔ do not edit)

```json
{
  "schema": 3,
  "machines": {
    "<machine id>": {
      "last_probe_attempt": "2026-10-19T12:00:00Z" | null,
      "last_probe_ok": true | false | null,
      "last_seen": "timestamp of the last successful probe" | null,
      "probed_from": "machine that ran the last successful probe" | null,
      "capabilities": {"python": "...", "psql": bool, "adb": bool, "claude": bool, "codex": bool,
                       "venv_ok": bool, "venv_detail": "bin/gideon-venv check output verbatim", "initdb": bool,
                       "codex_hooks": "trusted / untrusted / modified / mixed:… / error:… / none / \"\"",
                       "codex_session_hooks": "trusted / mixed:… / missing:… / error:… / \"\""} | null,
      "error": "reason the latest probe failed; empty string on success"
    }
  }
}
```

`last_probe_ok = false` with non-null `capabilities`: the last successful result is kept ("possibly stale"), not obtained this
time — use `last_seen` / `probed_from` to judge freshness.

## Drift test (`tests/test_fleet.py`)

`fleet.problems(root)` checks: the snapshot exists and is valid JSON, `schema` matches the code constant, the key set of `machines` equals
the `dev_clone` machines in `machines.toml` (adding / removing a dev_clone machine requires rerunning `fleet probe`,
or the drift test fails), and each machine's field set matches the code schema. The test runs `problems()` against the real
`docs/generated/fleet-capabilities.json`; red means rerun `fleet probe` or the code schema changed without a sync.

## CLI

- `bin/gideon-dev fleet probe`: probe for real, merge with the in-repo snapshot, write and print.
- `bin/gideon-dev fleet show`: print the existing snapshot only, no probing (a quick look before changing code).

## First real run (from a dispatch session on server)

Running `bin/gideon-dev fleet probe` on server (`~/Personal/Gideon`, a main clone separate from the worktree):

- `server` (this host, probed locally): `python3` 3.12, `.venv` ready, `psql`/`claude`/`codex` on PATH, no `adb`.
- `rusty` (real `ssh rusty`): `python3` present, `.venv` **not ready** (`bin/gideon-venv check` → missing test /
  runtime deps — exactly what this command is for; previously only found by ssh-ing in by hand), `claude`/`codex` present
  (`/Users/rusty/.local/bin/`), no `psql`/`adb`.
- `mac`: unreachable from server (no `ssh` alias, see above); the entry stays
  "never probed" until it's run on the mac itself.

The result was committed to `docs/generated/fleet-capabilities.json`.
