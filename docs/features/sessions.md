+++
id = "sessions"
title = "Personal session archive"
summary = "gideon-dev sessions sync|find|distill|candidates: incrementally ships personal-project sessions to the NAS personal area (SHA256-verified, no re-upload / never overwrites a larger file), searches them by body text, and distills knowledge-card candidates; company sessions belong to dev-harness."
expert = "gideon-dev"
paths = ["src/gideon/sessions/**"]
design = ["docs/design/sessions.md"]
tests = ["tests/test_sessions.py"]
+++
- Ownership is decided by the session cwd (`scope.py`: `~/Personal`, external repos and their worktrees, dispatch worktrees, `~/Work/android`; company repos are not archived); writes only `transcripts/personal/`, work is read-only for comparison.
- Runs on three hosts: `sessions-sync` (mac) / `-friday` / `-rusty`; dispatched sessions live in Gideon's own `claude-home/` and `codex-home/`, scanned too.
- ⛔ Never overwrite a larger file on the NAS (see the destinations table in the design doc).
- A transfer counts only after SHA256 verification; find prints the resume command.
- No re-upload of pruned data: sessions whose mtime is already past the NAS retention window are skipped (`expired` in `archive.sync`); see `docs/design/nasprune.md`.
- Body search: `find` also searches personal session bodies by default (`--no-body` disables it); it only reads local personal sessions and never touches work / unknown bodies.
- Distillation: `sessions distill` takes only Alex's messages and turns them into candidates via the runner (`distill.py`, registered as `session-distill`), tagged with `session_id` and deduplicated against knowledge cards / earlier candidates. ⛔ It never writes knowledge/ directly.
