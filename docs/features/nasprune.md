+++
id = "nasprune"
title = "Scheduled cleanup of Synology records (2 years)"
summary = "gideon-dev logs prune: units in logs / findings / transcripts / artifacts whose newest mtime is ≥ 730 days old, listed / deleted via rsync only and read back after deletion; dry run by default, real deletes only with armed=true in config/nasprune.toml; never touches memory / pg / models / hubs."
expert = "gideon-dev"
paths = ["src/gideon/dev/nasprune.py", "config/nasprune.toml", "tests/test_nasprune.py"]
design = ["docs/design/nasprune.md"]
tests = ["tests/test_nasprune.py"]
+++
- Scopes and retention are code constants (`SCOPES` / `RETENTION_DAYS`); dirs in FORBIDDEN are never touched, locked by tests.
- The repo has `armed = true` (authorized by the owner; set back to false for dry run only). Scheduled job nasprune-server runs daily on server.
- No re-upload: sessions sync / logship don't upload files past retention.
