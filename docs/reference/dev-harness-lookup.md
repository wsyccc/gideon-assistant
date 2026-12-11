# Looking up lessons from the dev harness (read-only)

The dev harness (`~/Work/Auto/acme_auto`) is the owner's **work** harness; it has hit many pitfalls and has many mature designs. Gideon borrows its **practices**: ⛔ never imports its code at runtime, never writes its DB or backlog, never writes to `transcripts/work/` on the Synology. All lookups are read-only.

## Where to look first

| To find | Command (on MacBook / rusty / server) | Notes |
| --- | --- | --- |
| What past session transcripts discussed | `session-search <keywords…> [--since 2026-09-01] [--limit 10]` | Covers 20k+ work sessions on three machines; results are "leads, unverified", read the original |
| Where a session is, how to resume / retrieve it | `session-find <session-id prefix|title|dir keyword>` | To read it, run the given `bin/card history --session … --around turn:N` at the dev-harness repo root |
| Verified lessons in a domain (knowledge cards) | `brain-recall <domain> <keywords>` | Domains: `auto` `autodev` `pm` `lark` `review` `frontend` `backend` `ui`; prints absolute card paths to Read |
| Detours actually taken | `domains/auto/knowledge/detours-log.md` | pods / watcher / accounts / OTP etc. |
| A feature's design doc | `AGENTS.md` §0.5 -> `docs/design/nav/<category>.md` | One main design doc per feature |
| Why a hard gate / rule exists | `AGENTS.md` §0.2, `REVIEW_GUIDE.md` | Each gate links to its incident write-up |
| What is on the Synology, how to search it | `nas-catalog [keyword]` | Lists only the work half |
| Whether X was ever scheduled | `brain-backlog list --all-machines` | The dev harness's backlog, not Gideon's |

## Already borrowed (don't re-research)

| Dev-harness source | Gideon location | What was borrowed |
| --- | --- | --- |
| `lib/accounts/ratelimit.py` | `src/gideon/dev/quota.py` | Narrow banner detection, local time zone, weekly-quota date forms, plan B (a past time doesn't roll to tomorrow) |
| `lib/podwatcher/ratelimitgate.py` | `src/gideon/dev/relay.py` | Bad values are never silently suppressed, self-verifying wait wording |
| Session JSONL `quotaLimits.resetsAt` | `quota.classify_record` | Structured reset times win; zero requests while waiting |
| `githooks/pre-push` + the SIGPIPE fix | `githooks/pre-push` | `trap '' PIPE` + draining stdin; `core.hooksPath` must be set by `bin/bootstrap`, otherwise the hook is dead |
| `docs/design/nas-sync.md` / `session-registry.md` | Planned `gideon-dev sessions` | Ownership by cwd, archived only after SHA256 verification, source data never deleted before archiving is confirmed |
| `docs/design/doc-layers.md` | This repo keeps `AGENTS.md` short | The entry only navigates; detail sinks into design docs |

## Gideon's own places on the Synology

- Project entry: `nas:~/memory/personal/gideon/README.md` (old `personal_auto` / `life_auto` keep migration pointers)
- Personal session archive (planned): `nas:~/transcripts/personal/<engine>/<machine>/<profile>/`
- Evidence and release snapshots: `nas:~/artifacts/personal/gideon/`
- Family facts: `nas:~/memory/personal/family-assistant/`, `nas:~/memory/personal/home-network/`

On the MacBook `ssh nas` goes through `ProxyJump server-remote`; the Synology has no SFTP, so transfer files with `rsync` or `ssh nas 'cat > target' < source`.
