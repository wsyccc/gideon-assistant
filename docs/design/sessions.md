# Personal session archive (gideon-dev sessions)

Development / discussion sessions of Gideon and personal projects are archived to the NAS, separate from company sessions: dev-harness writes `transcripts/work/`, Gideon writes only `transcripts/personal/` (work is read-only, for comparison).

## Usage

```bash
bin/gideon-dev sessions sync [--dry-run]     # incremental archive (scheduled jobs sessions-sync*, see config/services.toml)
bin/gideon-dev sessions find <id-prefix|dir|title keyword>   # where it is, whether archived, how to resume
bin/gideon-dev deploy apply                  # install the scheduled archive on this machine (launchd)
```

## Where it runs and what it scans

| Machine | Scheduled job (every 15 min) | Mainly which sessions |
| --- | --- | --- |
| MacBook | `sessions-sync` | Gideon development / discussion |
| friday | `sessions-sync-friday` | the three external repos (account pool / local_llm / agent-dev-harness), Gideon dispatch |
| rusty | `sessions-sync-rusty` (code follows main via `repo-autosync-rusty`, logs reach the NAS via `logship-rusty`) | the check-in project `~/Work/android` |

Scans `~/.claude*/projects`, `~/.codex*/(sessions|archived_sessions)`, plus Gideon's own session directories (dispatch sessions are not written to `~/.claude*`):
`~/.local/state/gideon/agents/claude-home/{*,ask/*}`, `~/.local/state/gideon/dispatch/codex-home/*` (these expire and are deleted, so the 15-minute round must get there first).

## Ownership (by session cwd; `sessions/archive.py::classify` + `sessions/scope.py`)

| cwd | Class | Handling |
| --- | --- | --- |
| `~/Personal/…` (any user) | personal | archived |
| External repos (`config/extrepos.toml`): main clone, worktrees in `git worktree list`, `wt-accounts-dev-*` / `wt-llm-dev-*` / `wt-oss-dev-*` beside the main clone | personal | archived |
| Dispatch worktrees `…/worktrees/bl-xxxxxxxx` (under the state dir, or under `scratch_root` in `machines.toml`) | personal | archived (the dispatcher only dispatches personal projects) |
| `~/Work/android/…` | personal | archived |
| other `~/Work/…`, `~/code/…` (company) | work | untouched (dev-harness owns it; files are not read when the project dir name does not look personal) |
| anything else (home dir, /tmp, scratchpad, the runner's throwaway dirs) | unknown | counted only, not archived |
| sessions named in `~/.config/gideon/session-overrides.toml` | as named | for personal discussions opened in a work directory |

Overrides format:

```toml
[[session]]
id = "d9d90d15-3472-42fb-99a1-9ae4d2910bf1"
class = "personal"
```

⚠ Open Gideon discussions under `~/Personal/Gideon`, not under `~/Work/…`.

## Destination and what "archived" means

`nas:~/transcripts/personal/<claude|codex>/<machine>/<path relative to home>`, mirroring the work area. A session's companion directories (subagents / tool-results) are shipped with it; symlinks are not followed.

Each batch (≤100 files / 64MB) first compares, read-only, the **same relative path** under work and personal on the NAS, then decides:

| On the NAS | Action (report field) |
| --- | --- |
| identical content | not sent, the watermark points at the NAS copy (`already_on_nas`) |
| larger, and the local file is its prefix | not sent, not overwritten (`kept_larger_on_nas`) |
| larger in personal but different content | that one is left alone, the local one is saved as `<name>.gideon-alt` (`.gideon-alt-<hash>` if that is larger too; `diverged_saved_aside`) |
| absent, or smaller | sent to personal |

Sending = a tar unpacked into the target dir over `ssh nas`; the remote side immediately computes SHA256 for every file, and **only when all match is the watermark recorded** (`~/.local/state/gideon/sessions/index.json`, written per batch). Content is read once, so hash and upload are the same bytes. One round per machine at a time (`index.lock`; the colliding round reports `skipped_another_run`); symlinks (main jsonl, companion dirs, attachments) are not followed. Compare / transfer failure → not sent, not recorded, retried next round, `sync` exits 1. ⛔ Neither local originals nor NAS copies are ever deleted.

## Status

- The resume command `sessions find` gives for a dispatch session carries `CLAUDE_CONFIG_DIR` / `CODEX_HOME` (dispatch codex credentials are deleted at close).
- friday / rusty have no service-health: a stopped archive sends no push; check `~/.local/state/gideon/sessions/sync.log`.
- The part of dev-harness that archives these session types on friday / rusty into the work area can be stopped (after rollout and readback).
- Not archived: `~/Work/scripts*` (dev-harness does not ship it either, so neither side has a backup; scheduled separately).
- Not done yet: restore, a scheduled distill job, body search of NAS-side (other-machine) archives.

## Body search and distillation

- `sessions find <term>`: when id / dir / title miss, it scans user / assistant body text of **local personal sessions**; hits carry a `match` snippet. `--no-body` disables it. Work / unknown session bodies are never read.
- `sessions distill [--limit N] [--dry-run]`: looks only at sessions under `~/Personal` and named ones (user messages in dispatch / external-repo sessions are task briefs, not distilled), takes Alex's messages from the recently grown ones and, via the runner (qwen → codex → claude), distills "convention / decision / fact" candidates appended to `~/.local/state/gideon/sessions/candidates.jsonl` (each with `session_id` and `quote`). The watermark `distilled.json` is keyed by file size; on failure it is not advanced and the session is retried next round. Dedup: a candidate is dropped if its word overlap with a knowledge card or earlier candidate is >= 0.5. `sessions candidates` lists them; after review, add them manually with `knowledge add`. ⛔ distill never writes knowledge/ directly.
- The agent call site is registered as `session-distill` (config/agent_uses.toml).

## Off-the-shelf options considered (for friday / rusty)

- Candidates: (1) plain rsync (free, actively maintained, GPL-3): no "do not overwrite a larger NAS file, do not send content already in the other tree" rule; (2) Syncthing (MPL-2.0, actively maintained): two-way sync plus a resident process and port, while this needs one-way archiving with no deletes; (3) restic (BSD-2) / Synology Hyper Backup: packed format, but `find` needs to read plain files; (4) dev-harness's nas-sync: only for company sessions, not Gideon's to install.
- Security: keeps the existing `ssh nas`; no new port, nothing sent to third parties, no cost.
- Conclusion: write our own — add the rules to the existing `sessions sync` in this repo; the other machines only need one more scheduled job each.

## Source of truth, derivation, fallback, future change

- Source of truth: personal project list = `config/extrepos.toml` + `scratch_root` in `machines.toml` + constants in `sessions/scope.py`; where it runs = `config/services.toml`; whether it was sent = the files on the NAS themselves (the watermark is only a convenience cache; if lost, files are compared again, not resent).
- Derivation: ownership is computed each round from the recorded cwd; the worktree list comes live from `git worktree list`.
- Agent fallback: archiving is decided entirely by code, no model; undecidable = unknown, counted and not sent.
- Future change: a new external repo only edits `extrepos.toml` (⛔ company repos are not registered); a new session directory edits `_claude_dirs` / `_codex_dirs` in `archive.py`; a new machine adds one entry in `services.toml`.
