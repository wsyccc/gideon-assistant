# Personal session archive (gideon-dev sessions)

Gideon's development / discussion sessions are archived to the NAS, separate from dev-harness work sessions: dev-harness only manages `transcripts/work/`, Gideon only manages `transcripts/personal/`.

## Usage

```bash
bin/gideon-dev sessions sync [--dry-run]     # incremental archive (scheduled job sessions-sync, see config/services.toml)
bin/gideon-dev sessions find <id-prefix|dir|title keyword>   # where it is, whether archived, how to resume
bin/gideon-dev deploy apply                  # install the scheduled archive on the MacBook (launchd)
```

## Ownership (by session cwd; code in `src/gideon/sessions/archive.py::classify`)

| cwd | Class | Handling |
| --- | --- | --- |
| `~/Personal/…` (any user) | personal | archived |
| `~/Work/…`, `~/code/…` | work | untouched (dev-harness owns it; skipped by project dir name without reading files) |
| anything else (home dir, /tmp, scratchpad) | unknown | counted only, not archived |
| sessions named in `~/.config/gideon/session-overrides.toml` | as named | for personal discussions opened in a work directory |

Overrides format:

```toml
[[session]]
id = "d9d90d15-3472-42fb-99a1-9ae4d2910bf1"
class = "personal"
```

⚠ Open Gideon discussions under `~/Personal/Gideon`, not under `~/Work/…`.

## Destination and what "archived" means

`nas:~/transcripts/personal/<claude|codex>/<machine>/<path relative to home>`, mirroring the dev-harness layout. A session's companion directories (subagents / tool-results) are shipped with it.

Each session is packed into one tar and unpacked into the target dir over `ssh nas`; the remote side immediately computes SHA256 for every file. **Only when all of them match the local SHA256 is the watermark advanced** (`~/.local/state/gideon/sessions/index.json`). Mismatch / transfer failure -> not recorded, retried next round. ⛔ Neither local originals nor NAS copies are ever deleted.

## Status

- MacBook: scheduled job `sessions-sync` (launchd `com.example.gideon.sessions-sync`) every 15 minutes.
- On Rusty, `~/Work/android` is classified as work and skipped, so sessions dev-harness already archived are not shipped twice.
- Runs from the dev checkout for now; once Friday is live, the gideon-archive process in the release directory takes over.
- Not done yet: restore, install on Friday / Rusty, a scheduled distill job, body search of NAS-side (other-machine) archives.

## Body search and distillation

- `sessions find <term>`: when id / dir / title miss, it scans user / assistant body text of **local personal sessions**; hits carry a `match` snippet. `--no-body` disables it. Work / unknown session bodies are never read.
- `sessions distill [--limit N] [--dry-run]`: takes Alex's messages from recently grown personal Claude sessions and, via the runner (qwen -> codex -> claude), distills "convention / decision / fact" candidates appended to `~/.local/state/gideon/sessions/candidates.jsonl` (each with `session_id` and `quote`). The watermark `distilled.json` is keyed by file size; on failure it is not advanced and the session is retried next round. Dedup: a candidate is dropped if its word overlap with a knowledge card or earlier candidate is >= 0.5. `sessions candidates` lists them; after review, add them manually with `knowledge add`. ⛔ distill never writes knowledge/ directly.
- The agent call site is registered as `session-distill` (config/agent_uses.toml).
