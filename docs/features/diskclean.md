+++
id = "diskclean"
title = "Scheduled local disk cleanup for Gideon"
summary = "gideon-dev disk clean: dispatch worktrees done/dropped for 3 days and clean+pushed, leaked pre-push copies, expired scratch dirs / backups / Claude sessions in allow-listed dirs (config/diskclean.toml), and 30-day-old service logs already shipped to the Synology; the list is logged before deleting and read back after; dry run by default, real deletes only when armed."
expert = "gideon-dev"
paths = ["src/gideon/dev/diskclean.py", "config/diskclean.toml", "tests/test_diskclean.py"]
design = ["docs/design/diskclean.md"]
tests = ["tests/test_diskclean.py"]
+++
- Criteria and protections are code (`ALLOWED_ROOTS` / `FORBIDDEN_DIRS` / `PROTECTED_NAMES` / `check_conf`); config only holds the switch, days and allow-listed dirs.
- Worktrees are removed only via git (⛔ never --force); unjudgeable → never deleted. Scheduled job diskclean-server runs daily on server.
- ⛔ Never cleans shared software caches (owned by the swclean card), `.quarantine-*` (separate secret-retirement process), `face/` or credentials.
