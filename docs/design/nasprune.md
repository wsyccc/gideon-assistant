# Scheduled cleanup of records on the Synology (nasprune)

Design decision: logs, findings, conversation sessions and artifacts on the Synology older than 2 years are all deleted. Source of truth: `src/gideon/dev/nasprune.py` (registry and criteria all live there).

## Scopes (`nasprune.SCOPES`, nothing hardcoded elsewhere)

| Scope | Synology dir | Unit |
| --- | --- | --- |
| logs | `logs/gideon` | `<host>/<program id>/<file>` (one month file / one record file) |
| findings-backup | `findings/backup` | one dir per day |
| findings-legacy | `findings` (excluding backup/) | first-level dirs |
| transcripts | `transcripts/{personal,work,unsorted}` | Claude session = `<session>.jsonl` + same-named sidecar dir; Codex session = one file |
| artifacts | `artifacts` | `<kind>/<name>` (design / personal / plans / work) |

⛔ Never touched (`nasprune.FORBIDDEN`, locked by tests): `memory/` (knowledge), `pg/` (databases and dumps, rotated separately), `models/`, `hubs/` (dev-harness cleans after 1 year), `pod-salvage/`, `tmp/`, `.ssh`.

## Criteria and protections

- A unit expires only when the **newest mtime in its whole tree** is ≥ `RETENTION_DAYS` (730) old; the dir's own mtime is ignored. The Synology's `--list-only` gives local time at minute precision — fine for day-level judgments.
- `MIN_RETENTION_DAYS` (365) is the floor; a shorter value on the command line → refused.
- **Every** unit in a scope expired → refuse to wipe the scope (usually a clock / listing error); report an error, delete nothing.
- rsync only: `rsync -r --list-only` lists; deletion = empty dir + filter rules (allow only expired units and their subtrees, `- *` protects everything else) + `--delete`; ancestor dirs are mirrored on the sender so they aren't treated as deletable; `* ? [` in file names are escaped. After deletion everything is relisted: expired units must be gone and unexpired ones must all remain, otherwise an error is recorded.
- A scope failing to list / delete (rsync non-zero, timeout, can't start) only records an error for that scope without affecting others; the round returns rc=1 and pushes Bark.
- Parent dirs may be left empty after deletion (ignored; zero size).

## Dry run first, then real deletion

`bin/gideon-dev logs prune` is a dry run by default (lists, persists `~/.local/state/gideon/nasprune/last-run.json`, appends `history.jsonl`; both are records shipped to the Synology by logship).
`--execute` deletes for real, but also needs `armed = true` in `config/nasprune.toml`; **the repo currently has `armed = true`** (authorized by the owner).
The scheduled job `nasprune-server` (server, daily at 04:23, `config/services.toml`) runs `logs prune --execute`: without authorization it is a daily dry run;
Bark (passive) when something was really deleted or errored; each round is summarized in `history.jsonl`. `--base <Synology prefix dir>` is only for an on-target dry-run area (e.g. `tmp/…`).

## No re-upload (deleted old data must not be synced back)

- Gideon `sessions sync` (`sessions/archive.py`): if every file of a session is past retention → not uploaded (`expired_not_uploaded`). Its watermark is already local size+mtime, so uploaded files aren't re-sent; this covers "watermark lost / new machine".
- `logship`: old record files past retention are no longer uploaded; service logs only append new bytes per watermark, never re-upload.
- dev-harness's session sync (its own watermark, not in this repo) is unchanged. It uploads per local file watermark, so old local sessions aren't re-sent while the watermark exists; only a lost watermark could re-upload — a real fix needs the same "skip past retention" in dev-harness (listed as not done in progress).

## Known boundaries

- At first launch the oldest Synology data was recent, so **no unit has expired yet** (measured 0); the first real expiry is about two years out.
- Whether artifacts should keep some permanent items (e.g. final design drafts): decided "clean them too"; to exempt something, add `skip_top` to `SCOPES`.
