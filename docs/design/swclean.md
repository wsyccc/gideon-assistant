# Cleaning old shared-software versions and package caches on the four hosts

> Takes over these groups from dev-harness artifact-prune: software-versions (claude / codex parts), node-versions, node-gyp, pkg-caches,
> npx-cache, yarn-cache, Playwright browsers (the two entries under software-versions); plus npm's `_cacache`. The dev-harness code is read-only reference, no runtime dependency.
> Sits beside `disk clean` (`diskclean.md`, which only removes what Gideon produced); merging them into one entry point belongs to gideon-dev (which owns the diskclean code).

## How it runs

friday's launchd service `swclean-friday` (`config/services.toml`, once a day): `services/sw_clean/run.py run` →
`src/gideon/hostguard/swclean.py`, which runs `src/gideon/node/swclean.py` on each host over SSH (stdlib only, the target's own python3).
It lives on friday because only friday has SSH to all four.

| Command | What it does |
| --- | --- |
| `bin/gideon-python services/sw_clean/run.py plan` | List only: what would be deleted and why each item is kept; no push, no ledger |
| `bin/gideon-python services/sw_clean/run.py run` | Real cleanup (list only while `armed = false` in `config/swclean.toml`) |
| add `--host rusty` / `--json` | One host only / machine-readable output |

## What each host cleans (`config/swclean.toml`)

| Host | Groups |
| --- | --- |
| friday, rusty, server | claude-versions, codex-releases, node-versions, node-gyp, npm-cache, npx-cache, yarn-cache, pkg-caches, playwright-browsers |
| mac (only when reachable) | claude-versions, codex-releases, node-gyp, npm-cache, pkg-caches, playwright-browsers — an interactive machine whose personal projects elsewhere are invisible, ⛔ no cleaning of node versions / yarn / npx |

## Criteria (all in the node script, judged live on the target)

Versions (claude / codex standalone and app-server-daemon / nvm node):

- The whole group is re-judged against the live state before every single deletion; unreadable reference files → the node group is left untouched and recorded as failed; `lts/<codename>` pins that major.
- In use = what `~/.local/bin/claude`, `~/.local/bin/node` and codex's `current` point at; undeterminable (no symlink / broken) → keep the whole group.
  Without `~/.local/bin/node`, node follows the nvm default alias along the alias chain; `lts/<codename>` is **the one version** written in that file
  (not the highest of that major); unrecognized alias / version not installed → keep the whole group.
- Keep: the version in use, newer ones, the **previous rollback version** (highest below the in-use one that runs), and anything installed less than `min_age_days` ago.
- Keep: held by a process (`lsof` + process command lines), or any symlink pointing at **or passing through** it (`~/.local/bin`, `~/bin`, `/usr/local/bin`,
  `/opt/homebrew/bin`; resolved segment by segment, an intermediate hop inside a candidate counts, not just the final target).
- node also keeps: versions written in the pm2 dump / crontab / launchd·systemd units / shell rc / `~/services` scripts / agent config,
  versions named by `.nvmrc`, `.node-version`, `nvm use N` or nvm aliases, and versions holding "global packages installed only here" (deleting would lose the tools).
  `~/.cache` is not searched for pins, except the team-repo mirror `~/.cache/devharness-team-mirror` (on server only it pins the team repo's version).
- claude layout on mac (`versions/X` is a symlink into `versions/bundles/…`): delete the bundle together with the symlink; leave links pointing elsewhere.

The Playwright browser group (judged by live packages and version pins) and the macOS privacy directories that hang when listed: see `swclean-playwright.md`.

Caches:

- npx: a whole `~/.npm/_npx/<hash>` tree untouched for `cache_days` days and not running.
- yarn v1: entries untouched for `cache_days` days that no local project's `yarn.lock` wants (matched by the sha1 in the entry name; names without a sha1 go by age).
- npm: `~/.npm/_cacache` is one index + content set, cleared whole only above `npm_cache_min_gb` (equivalent to `npm cache clean --force`); renamed first, then deleted.
- node-gyp: headers are deleted only when that node version is neither installed nor pinned after cleanup.
- pip / Homebrew downloads: single files written at least `cache_days` days ago.
- While `npm install` / `yarn install` / `pip install` / `brew upgrade` is running, the matching group is left untouched.
- The npm and npx groups also count `npm exec` / `npx`, which often stay resident (MCP servers). Not "installing" if started over 1 minute ago with a child / grandchild running
  `node_modules/.bin/…` (program already up), or started over 1 hour ago; everything else counts. Only the start of the command counts, a prompt mentioning npx does not.
- yarn re-checks lock files before deleting: known ones are fingerprinted before each deletion (a branch switch / lock edit is re-read), and a full search now and then catches new ones; unreadable → stop this group.

Protections: roots are hard-coded; a root symlinked elsewhere → the whole root is left; symlinks inside caches are neither followed nor deleted; the path is re-checked to be inside the root before deleting;
if `ps` / `lsof` cannot be read (not even itself listed) → nothing on that host is deleted.

Only "the very thing that was listed" is deleted: device + inode + ctime, and the newest mtime / ctime in the tree unchanged (a same-named directory swapped in concurrently, or an
in-place unpack preserving old timestamps, is kept); directories are emptied through the opened fd, so a same-named directory swapped in mid-deletion is not touched. Files and `_cacache` are first
renamed to a temporary name, then verified; on a mismatch they are renamed back (if impossible, the temporary name is kept and reported, ⛔ never overwriting someone else's). Mount points are detected with `ismount` and
`/proc/self/mountinfo` (only that shows a same-disk Linux bind mount); unreadable table → no deletion. Anything unreadable while sizing → the item is kept and recorded as failed.
`.nvmrc` / `yarn.lock` and the like are read only if regular files (pipes / devices are skipped, so nothing hangs).

## Flow graph `swclean`

<!-- flowgraph:swclean -->
```mermaid
graph TD
    START --> pick
    apply --> record
    notify --> END
    pick -.->|done| settle
    pick -.->|go| plan
    plan -.-> apply
    plan -.-> record
    record --> pick
    settle -.-> notify
    settle -.->|quiet| END
```

- `plan` is read-only; `apply` runs only with `run`, `armed`, no problems and something to delete. The script judges again before deleting and reads back afterwards: paths gone,
  `node -v` / `npm -v` / `claude --version` / `codex --version` unchanged, symlinks intact; it reports bytes freed and free space before and after.
- `settle` records (`~/.local/state/gideon/swclean/history.jsonl`, `last-plan.json`) and dedupes; `notify` posts to the ops thread (`cleanup` category).
- Unknown outcome (connection lost mid-deletion): no rerun this round; the next round re-inventories and deletes only what is still judged deletable.

## A failure is reported once

Each host's problems are keyed (`state.json`): unreachable / can't judge usage / unknown outcome by category, deletion errors by content; the same thing is not pushed again until fixed,
and an unsent one is retried next round. mac being unreachable is normal and reported only after `offline_alert_days` days in a row. A round freeing more than `report_min_freed_mb` sends one summary.

## Existing options evaluated

- Candidates: (1) schedule `nvm uninstall` / `npm cache clean` / `yarn cache clean` / `pip cache purge` / `brew cleanup` separately;
  (2) directory / age based deleters such as `npkill`, `tmpreaper`; (3) Claude Code / codex's own old-version cleanup.
- Maintenance: (1) by each tool; (2) low activity; (3) follows CLI updates, yet old versions were still observed on friday / rusty.
- License: all free / open source or bundled.
- Safety: none checks whether another symlink / pm2 / crontab / .nvmrc still points at a version; `yarn cache clean` ignores project lock files.
- Decision: write our own — the deletion criteria span tools (in use / previous / held / referenced), which no off-the-shelf command offers; the cleaning granularity still follows upstream (npm cleared whole).

## Source of truth and periodic checks

The source of truth is each host's live state (version directories, symlinks, process table, reference files) and `config/swclean.toml`; each round's result is in `history.jsonl`;
`service-health` watches by `max_silence` that the scheduled job runs.

## How changing facts are derived

The in-use version is read from the symlink each time; "unused for how long" is the newest mtime in the whole tree; the previous version is by numeric version order, no version table is stored.

## Agent fallback

No model: all criteria are deterministic; anything undeterminable is not deleted, the reason is recorded, and it is judged again next round.

## What may change / what to do on errors

- A new install layout (e.g. claude moves directories) → unrecognized symlinks / names are left alone, only less gets cleaned; add the root and layout in the script.
- To stop real deletion: commit and push `armed = false`. To add / drop a group: edit `config/swclean.toml`.
- A version wrongly deleted: `nvm install <version>`, reinstall the CLI version; caches re-download on the next install.
