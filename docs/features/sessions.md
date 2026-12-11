+++
id = "sessions"
title = "Personal session archive"
summary = "gideon-dev sessions sync|find|distill|candidates: incrementally ships sessions under ~/Personal to the NAS (SHA256-verified), searches them by body text, and distills knowledge-card candidates (with source session, deduplicated); fully separate from dev-harness work sessions."
expert = "gideon-dev"
paths = ["src/gideon/sessions/**"]
design = ["docs/design/sessions.md"]
tests = ["tests/test_sessions.py"]
+++
- Ownership is decided by the session cwd; only `transcripts/personal/` is managed.
- A transfer counts only after SHA256 verification; find prints the resume command.
- No re-upload of pruned data: sessions whose mtime is already past the NAS retention window are skipped (`expired` in `archive.sync`); see `docs/design/nasprune.md`.
- Body search: `find` also searches personal session bodies by default (`--no-body` disables it); it only reads local personal sessions and never touches work / unknown bodies.
- Distillation: `sessions distill` takes only Alex's messages and turns them into candidates via the runner (`distill.py`, registered as `session-distill`), tagged with `session_id` and deduplicated against knowledge cards / earlier candidates. ⛔ It never writes knowledge/ directly.
