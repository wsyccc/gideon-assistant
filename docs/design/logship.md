# Ship all logs and records to the Synology (logship)

Design decision: logs and records from our code all live on the Synology, and it must be obvious at a glance which program each came from. Hosts keep only short-term caches.

## Destination

`nas:~/logs/gideon/<host>/<program id>/…`, with a `README.md` index at the root (generated from the registries, refreshed after each upload).

- **Service logs**: `log` of each service in `config/services.toml` → `<host>/<service id>/<YYYY-MM>.log` (one file per month, UTC).
- **Record files**: entries with `kind = "record"` in `config/records.toml` (registry of long-lived local files) → `<host>/<record id>/<original name>`.
  `kind = "cache"` (locks, watermarks, rebuildable, contains credentials) is not uploaded. SQLite files such as `gideon.db` get a consistent snapshot via the backup API before upload.

## How it ships (`bin/gideon-dev logs ship`, scheduled jobs logship-server / logship-mac)

rsync only, ⛔ never `ssh nas '<sh>'` (floods the DSM login log; same as dev-harness nashub). Two rsyncs per round: transfer, then verify.

1. Service logs append their **new bytes** past a watermark (inode + offset) to local `~/.local/state/gideon/logship/stage/<host>/<id>/<month>.log`;
   rotated / truncated logs (inode changed or shrank) are read from the start; a crash between append and watermark is repaired next round by truncating the extra bytes first — no duplicates.
2. Record files are symlinked into the stage (`rsync -L` follows them).
3. One `rsync -rLtR` (`-R` + `/./` makes the Synology's rsync 3.1.2 create the `<host>/<id>/` levels itself — it lacks `--mkpath`);
   then a `rsync -n --checksum -i` dry run: **landed only with no differences** (size + whole-file hash). Differences → retransfer once; still inconsistent → exit code 1.
   Record files are live; ones that changed mid-transfer count as `live_unverified` and only warn.
4. Synology unavailable → rsync fails with exit code 1, the stage spool stays (the watermark tracks stage appends, not uploads) and is uploaded after recovery — nothing lost or duplicated.
5. Only verified stage month files older than the current month are deleted; files on the Synology are cleaned by nasprune per retention (see `docs/design/nasprune.md`); old record files whose mtime is past retention are no longer uploaded (no re-upload).

⛔ Preconditions: `~/logs/` exists on the Synology (created once); the original local log files are **never truncated** (concurrent appends would lose bytes) — local
rotation to "short-term only" is a separate item; for now local files keep growing and the Synology holds a complete copy.

## Registry completeness (new long-lived local file without registration → red)

- `tests/test_logship.py::test_every_local_state_literal_in_source_is_registered` scans `src/` and `services/` for hardcoded
  `~/.local/state/gideon/<name>`, `.rules-gate/<name>` and `state_root().parent / "<name>"` literals; each must be covered by `records.toml`.
- `bin/gideon-dev logs check` lists unregistered entries in the real local state dir and top level of `.rules-gate/` (the `logs ship` report also includes `unregistered`).
- A file matched by several entries: earlier entries claim first; files already shipped as service logs are not shipped again as records.

## Locating

`bin/gideon-dev logs find <program id|keyword> [--remote]`: Synology directory, local path, writer and owner expert; `--remote` also lists existing files on the Synology.
`bin/gideon-dev logs readme` prints the index (same as the README at the Synology root).

## Known boundaries

- Container logs on Ubuntu4 are out of scope (no Gideon repo there); schedule separately if needed.
- Retention cleanup (records default to 2 years) is in `docs/design/nasprune.md` (dry-run by default; no real deletes without authorization).
- `.rules-gate/` in dev-session worktrees is not shipped (one per worktree, rebuildable); each host's main repo copy is.
