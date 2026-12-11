> **Gideon deployment.** Code lives in this directory; on server it runs under pm2 as `ai-usage-exporter`
> (`config/services.toml`; interpreter `bin/gideon-python`, psutil in `requirements-runtime.txt`). Runtime dir on
> server: `~/services/ai_usage/` with a `.env` holding only non-secret settings (port, poll intervals; never
> committed). The two auth tokens `AI_USAGE_TOKEN` / `CLAUDE_PUSH_TOKEN` have their source of truth in the NAS secret
> table `ai-usage.env`; the exporter, the statusline and the `svchealth` temperature alert read its 0600 local cache
> `~/.config/gideon/ai-usage.env` (rebuilt by `bin/gideon secret refresh`; the cache wins over stale same-named
> values in the runtime `.env` or the process environment). HA's REST sensors use the same read token via
> `ai_usage_authorization` in HA `/config/secrets.yaml`, so rotation must update both sides.
>
> **Rotation:** write the new value to a 0600 temp file -> `bin/gideon secret put ai-usage.env --from-file ...` ->
> `bin/gideon secret refresh` -> `pm2 restart ai-usage-exporter` (the exporter reads tokens only at startup; the
> statusline and temperature alert re-read the cache every time) -> update `ai_usage_authorization` in HA
> `secrets.yaml` and reload the REST sensors. `data/` and the pm2 `ecosystem.config.cjs` (copied from the template
> here) also live in the runtime dir. `~/services/ai_usage/claude_statusline.py` is a symlink into this directory
> (Claude's statusline on server calls that path).

# AI Usage Exporter

A single HTTP service on the Ubuntu server that provides:

- CPU, memory and root-disk usage of the Ubuntu server (refreshed every 2 s);
- the same metrics for the Mac mini `rusty@10.0.1.8` (multiplexed SSH, every 2 s);
- 5-hour and 7-day quota usage for the two Claude Code accounts `claude` and `claude_all` (see below for sources);
- the number of Claude Code Cloud / Remote Control sessions Anthropic sees per account (every 300 s by default,
  diagnostic only).

## Where quota numbers come from

The shared model-accounts quota board is the primary source; the exporter no longer polls the OAuth usage endpoint.

`/status` has a top-level `model_accounts` key (5 s TTL cache) that reuses
`model_accounts.quotaboard.load(PgCli(read_only=True))` to read the shared board (all `claude` / `codex` / `agy`
subscription accounts, plus API-key `credit_est.lots[*]` expiry tiers, mirrored to the top-level `credit_lots` key).
During the transition, `claude.<account>.rate_limits` is mapped from the board first, and the reserve semantics follow
the board's `reserved` / `reserve_pct` unchanged (`data_note` then reads "reached reserve line (kept for owner)" —
never "exhausted"). If the board is unreadable, the exporter falls back to per-machine statusline pushes
(`claude_statusline.py`). The old OAuth supplementary polling (`fetch_claude_usage`, `fetch_remote_claude_usage`,
`poll_claude_usage`, `credential_health`) has been removed entirely: the exporter never touches `.credentials.json`
or calls Anthropic's OAuth endpoints.

Statusline pushes (`claude_statusline.py`, the fallback when the board is unreadable):

- `install_statusline.py` writes the statusline command into each machine's `~/.claude` / `~/.claude_all`
  `settings.json`. Any existing command (e.g. the dev harness's `usage-wrapper.sh`) is kept verbatim as
  `--inner '<original>'`, receives the same stdin and still renders; its files and telemetry are never modified.
- Each push carries **who is logged in to that config dir** (`oauthAccount` in `.claude.json`: org_uuid +
  account_uuid). The exporter assigns the numbers to a dashboard account by identity, never by directory name
  (a mislabelled `~/.claude_all` once put team-account numbers onto the personal account). Unknown identity or an
  account not on the dashboard -> rejected. If the session environment has `CLAUDE_CODE_OAUTH_TOKEN` /
  `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN`, the quota belongs to that token's account, which `.claude.json`
  cannot prove -> the pusher reports "unprovable" and sends no numbers (the reason is visible in `/status`
  `claude_push`).
- Sending: done by a background subprocess so the statusline never stalls; sends on change, otherwise re-sends every
  5 minutes (so "N min ago" stays truthful); failures back off from 30 s to 10 min.
- The `--inner` command's stdin/stdout go through temp files and only the command itself is awaited — no pipe
  waiting for EOF: the dev-harness wrapper backgrounds its telemetry (`( ... ) & disown`, inheriting stdout), so a
  pipe would block the statusline until that finishes. After 8 s only the command itself is killed (whatever it
  printed is still shown); the process group is not killed, so background telemetry completes.
- Pending payloads are kept per config dir (token-authenticated sessions get a separate slot, so their "unprovable"
  never overwrites a logged-in session's numbers). Every render records its capture time; an older render that
  acquires the lock later does not touch the pending payload; while the same numbers are backing off or in flight,
  later renders only refresh the capture time. The ssh relay only accepts the JSON line the relay itself prints
  (`ok` / `status: rejected`); a wrong-interpreter exit 3 or a fallback exit 0 count as failures and back off;
  an exception inside `--relay` exits 1.
- The exporter compares old vs new **per window**: each window carries its own `captured_at_epoch` /
  `source_host`, and a window missing from a push keeps its previous value and timestamp. If a window is >= 10 min
  older than the latest update, `data_note` appends "(7-day window from X · N ago)". Snapshots reloaded at restart
  are re-checked against the dir's current login (not the cache).
- Only finite numbers are accepted: `json.loads` turns `1e999` / `Infinity` into inf and `NaN` into nan; a
  percentage outside 0–1000 or a non-finite `resets_at` / one beyond year 3000 is treated as absent
  (`finite_epoch`, shared by pusher and exporter). Old snapshots are sanitized the same way at startup, so one bad
  record cannot break `/status`. On server the pusher POSTs directly to `127.0.0.1:8765/claude`; other machines hand
  the record via `ssh server-remote` to `claude_statusline.py --relay` on server, which POSTs it (port 8765 is open
  only to HA; the push token never leaves server).
- Once a window passes `resets_at`, its old percentage is cleared (`window_reset: true`, old value kept in
  `used_percentage_before_reset`): usage since the reset is unknown (automation on the same account has no
  statusline), so it is not guessed.
- Dashboard note `claude.<account>.data_note`: e.g. "from mac · 12 min ago"; after 6 h it adds "no new session data
  since"; if nothing was ever received, it explains that opening one Claude session on a machine with the pusher
  installed will populate it. This is informational — not an alert, never pushed.

Design decision: do not refresh tokens or nag for re-login. The OAuth usage endpoint returns persistent 429s for
subscription accounts (anthropics/claude-code#31021, #30930, #31637), and so does the refresh endpoint; the exporter
refreshing tokens itself also raced the CLI over refresh-token rotation and regularly invalidated the CLI's login.
Each machine's CLI refreshes its own login when it is used.

### Existing options evaluated

- Candidates: (1) Claude Code's built-in statusline stdin `rate_limits` (official, free, no network, no credentials);
  (2) the dev harness's `claude-team-telemetry/statusline/usage-wrapper.sh` (writes only a local `usage-team.dat` for
  its own scanner; not ours to change); (3) community statuslines such as ccstatusline / ccusage (MIT, display only,
  no pushing); (4) keep querying the OAuth usage endpoint (persistent 429s, needs token refresh).
- Security: a push carries only two percentages, reset times and the login identity (org / account uuid, email) —
  never a token. Remote machines relay over the existing `ssh server-remote` (BatchMode); 8765 is not exposed to the
  LAN; the push token lives only on server.
- Decision: use (1) directly, extending the existing `claude_statusline.py` with identity, background sending and
  the ssh relay (the custom part is only transport); keep (2)/(3) verbatim as `--inner`; drop (4).

### Per-machine setup (`install_statusline.py`)

| Machine | Install | Pusher location | Transport |
| --- | --- | --- | --- |
| server | `bin/gideon-python services/ai_usage_exporter/install_statusline.py --host server --apply` | `~/services/ai_usage/claude_statusline.py` (symlink into the main clone, autosynced with main) | local POST |
| rusty | on server: `... install_statusline.py --host rusty --target rusty --apply` | copied to `~/.local/share/gideon/ai-usage/` | `ssh server-remote` |
| mac | in the mac's Gideon clone, after `git pull`: `bin/gideon-python services/ai_usage_exporter/install_statusline.py --host mac --apply` | same (copied) | `ssh server-remote` |
| friday | not installed: neither dir has a login identity (`oauthAccount` empty; runs on a setup-token), so pushes could not prove the account | — | — |

Without `--apply` it only checks; `--uninstall` restores the original command verbatim. It backs up to
`settings.json.bak-gideon-<time>` before writing and reads back afterwards; reruns are idempotent.

- Remote runs (`--target`) print the full report even on a non-zero exit (`remote_exit` + per-dir changed/backup),
  so a half-applied run is visible. Only `--apply` requires the remote pusher to match the repo
  (`pusher_matches_repo`); a missing/old pusher is not a failure for uninstall/check.
- Installers editing the same settings.json are mutually exclusive: the lock is on the directory of the
  symlink-resolved real file (so `~/.claude` and `~/.claude_all` symlinked to one file still exclude each other).
  After locking, it re-resolves and checks the directory inode; a retargeted symlink, replaced/missing directory or
  an unresolvable path (`missing/..`, which realpath folds lexically) triggers a short wait and relock (after 3
  failures: FileNotFoundError if the dir never appears, else "changed"). Read, temp file, replace and cleanup all
  go through the locked dir fd (never by path, never re-resolving the symlink).
- If settings.json changed between lock and read or between read and replace (Claude Code saving settings), the
  symlink was retargeted (even to identical content), or the locked dir was swapped -> that dir records a
  `problem` and nothing is written (not even "no change" is reported). An unreadable real directory (write+execute
  only) cannot be locked -> reported, nothing written. A symlinked settings.json is written through to its target;
  backups are created exclusively.
- On server, the installer first checks that the symlinked pusher matches the copy next to the installer; on
  mismatch it changes nothing (pull the main clone and run from there). A per-dir error is recorded on that dir
  only; the report stays complete.

After changing the pusher, rerun the install (copied pushers only update then); `/status`
`claude_push.<machine:dir>.pusher_outdated = true` means a rerun is due. New Claude Code sessions pick it up
(open ones may need a restart).

## Account identity checks (prevent cross-account usage mix-ups)

`claude` / `claude_all` are only **config directory names**; same-named directories on two machines are not
guaranteed to be logged in to the same account (this has happened: one machine's `~/.claude_all` was a personal Max
account while server's was the team account). The dashboard account = **the account logged in to that dir on
server**; all pushes are assigned by identity (org_uuid + account_uuid), never by directory name. Therefore:

- Every quota snapshot carries `identity` (`org_uuid` + email), exposed in `/status` as `account_email` /
  `account_org_type`, so you can check which account a number belongs to.
- Slot identity (`slot_identity`) is read **offline** from the login file's `oauthAccount` (same logic as the
  pusher: for the default `~/.claude`, read both `~/.claude.json` and `~/.claude/.claude.json`; if they disagree,
  identity is unprovable and everything is rejected; a non-string uuid counts as absent). It works even when the
  token is expired or rate-limited and costs no API quota. If the login file is missing or has no account_uuid, only
  a profile response obtained **with the token currently in that dir** counts, and its org and email must match
  the login file (the cache is bound to a token fingerprint `token_fp` = first 16 hex chars of sha256, stored only
  in the 0600 `claude_identity.json`, never in `/status`). Accounts without a snapshot also show slot identity in
  `/status`, not a cached one.
- The identity attached to local usage-endpoint numbers = **the profile response for the same token** (asked once
  per token), not `.claude.json`: the login file and credentials may belong to different people, and a re-login
  mid-request only labels the old numbers with the old login, which the store check then rejects. No profile / no
  account_uuid -> no usage query.
- The Ubuntu server's local config dir is **always authoritative**. Rusty is only a temporary fallback when the
  local query fails or answers for a different login than the slot's, and is accepted only if both `org_uuid` and
  `account_uuid` match **the slot's current login** (`slot_identity`, the same anchor pushes use; members of one team
  org share an org_uuid with separate quotas, so org alone proves nothing). Mismatches are recorded as
  `claude_poll.*.identity_mismatch` and **rejected** — better to show no data than another account's numbers.
- The store gate is a single place, `store_snapshot`: every snapshot (push, local usage endpoint, Rusty fallback) is
  checked against the slot's current org + account before storing; a mismatch raises `IdentityMismatch` and stores
  nothing (polling records `claude_poll.*.error = identity_mismatch`; a slot re-login between push routing and storing
  -> 409). Snapshots left from the slot's previous login do not count for this account; numbers for the current
  login replace them wholesale (even if the old capture time is newer).
- At startup, historical snapshots whose ownership cannot be proven (old-format Rusty snapshots) are dropped.
- With no trustworthy data, `rate_limits` still returns a structurally complete `null`, so HA sensors show unknown
  instead of template errors.

`claude_sessions.*.active` is attributed by directory name, so same-named directories on both machines must be
logged in to the same account, or session counts get mixed too. The exporter cannot guard this; only consistent
logins can.

## No token refresh, no re-login nags

The exporter never calls the token refresh endpoint and never writes any `.credentials.json` (refresh tokens rotate
on every use, so an exporter refresh can invalidate the CLI's own copy), and there is no "quota panel credentials ·
please re-login" push anymore. `/status` `claude_credentials.<account>` is diagnostic only: `oauth_usable`,
`access_expires_in_seconds`, `scopes_ok`, `credentials_age_hours`; the top-level `credentials_need_login` was removed.
The read-only Rusty fallback (one usage + profile query with Rusty's existing access token, accepted only when both
`org_uuid` and `account_uuid` match) remains and likewise never refreshes.

## Checking the service

```bash
cd /home/alex/services/ai_usage
pm2 status ai-usage-exporter
pm2 logs ai-usage-exporter --lines 50
curl http://127.0.0.1:8765/health
```

Full data with the token (tokens are in the local secret cache, see the top of this file):

```bash
set -a; source ~/.config/gideon/ai-usage.env; set +a
curl -sS -H "Authorization: Bearer $AI_USAGE_TOKEN" \
  http://127.0.0.1:8765/status | python3 -m json.tool
```

`claude_poll` is the supplementary usage-endpoint query status (`skipped` when the token has expired — normal, no
action needed); `claude_push` is the latest push per machine (accepted / rejected / unprovable identity, with reason).

`claude_sessions.*.active` counts real Claude processes by their transcript's last update: the process must still
exist and its transcript must have been updated in the last 5 minutes. This covers interactive and `claude -p`
sessions while excluding processes idling at the prompt. Ubuntu scans locally; Rusty is scanned from Ubuntu over
SSH; the active window is tunable via `CLAUDE_SESSION_ACTIVE_SECONDS`.

Anthropic's account sessions endpoint only covers Cloud / Remote Control, not ordinary local sessions, so its
`anthropic_registered` / `anthropic_online` are kept as diagnostics only and HA does not use them. Other Macs without
SSH access from Ubuntu must run `session_reporter.py` to report to `/sessions`; reports older than 30 s are dropped
from the aggregate.

## Home Assistant

The Ubuntu host firewall must allow Home Assistant to reach 8765. Allow only HA's fixed IP:

```bash
sudo ufw allow from 10.0.1.252 to any port 8765 proto tcp \
  comment 'Home Assistant AI usage'
```

Add to Home Assistant's `secrets.yaml` (value = `AI_USAGE_TOKEN`):

```yaml
ai_usage_authorization: "Bearer <AI_USAGE_TOKEN>"
```

Add to `configuration.yaml`:

```yaml
rest:
  - resource: "http://10.0.1.6:8765/status"
    scan_interval: 5
    timeout: 3
    headers:
      Authorization: !secret ai_usage_authorization
    sensor:
      - name: "Server CPU"
        unique_id: ai_usage_ubuntu_cpu
        value_template: "{{ value_json.hosts.ubuntu.cpu_percent }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Server Memory"
        unique_id: ai_usage_ubuntu_memory
        value_template: "{{ value_json.hosts.ubuntu.memory_percent }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Server Storage"
        unique_id: ai_usage_ubuntu_storage
        value_template: "{{ value_json.hosts.ubuntu.storage_percent }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Rusty CPU"
        unique_id: ai_usage_rusty_cpu
        value_template: "{{ value_json.hosts.rusty.cpu_percent }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Rusty Memory"
        unique_id: ai_usage_rusty_memory
        value_template: "{{ value_json.hosts.rusty.memory_percent }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Rusty Storage"
        unique_id: ai_usage_rusty_storage
        value_template: "{{ value_json.hosts.rusty.storage_percent }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Claude 5 Hour Usage"
        unique_id: ai_usage_claude_5h
        value_template: "{{ value_json.claude.claude.rate_limits.five_hour.used_percentage }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Claude Weekly Usage"
        unique_id: ai_usage_claude_weekly
        value_template: "{{ value_json.claude.claude.rate_limits.seven_day.used_percentage }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Claude 5 Hour Reset"
        unique_id: ai_usage_claude_5h_reset
        value_template: "{{ value_json.claude.claude.rate_limits.five_hour.resets_at_iso }}"
        device_class: timestamp
      - name: "Claude Weekly Reset"
        unique_id: ai_usage_claude_weekly_reset
        value_template: "{{ value_json.claude.claude.rate_limits.seven_day.resets_at_iso }}"
        device_class: timestamp
      - name: "Claude All 5 Hour Usage"
        unique_id: ai_usage_claude_all_5h
        value_template: "{{ value_json.claude.claude_all.rate_limits.five_hour.used_percentage }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Claude All Weekly Usage"
        unique_id: ai_usage_claude_all_weekly
        value_template: "{{ value_json.claude.claude_all.rate_limits.seven_day.used_percentage }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Claude All 5 Hour Reset"
        unique_id: ai_usage_claude_all_5h_reset
        value_template: "{{ value_json.claude.claude_all.rate_limits.five_hour.resets_at_iso }}"
        device_class: timestamp
      - name: "Claude All Weekly Reset"
        unique_id: ai_usage_claude_all_weekly_reset
        value_template: "{{ value_json.claude.claude_all.rate_limits.seven_day.resets_at_iso }}"
        device_class: timestamp
      # The "from X · N min ago" line on the quota cards (added by `ha_usage_cards.py rest-yaml`; shown here for reference)
      - name: "Claude Usage Note"
        unique_id: ai_usage_claude_note
        value_template: "{{ value_json.claude.claude.data_note }}"
      - name: "Claude All Usage Note"
        unique_id: ai_usage_claude_all_note
        value_template: "{{ value_json.claude.claude_all.data_note }}"
      - name: "Claude Active Sessions"
        unique_id: ai_usage_claude_active_sessions
        value_template: "{{ value_json.claude_sessions.claude.active }}"
        unit_of_measurement: "sessions"
        state_class: measurement
      - name: "Claude All Active Sessions"
        unique_id: ai_usage_claude_all_active_sessions
        value_template: "{{ value_json.claude_sessions.claude_all.active }}"
        unit_of_measurement: "sessions"
        state_class: measurement
```

Run Home Assistant's configuration check, then restart Home Assistant.

Quota card data notes: `ha_usage_cards.py` runs on the HA host (`sudo python3`, stdlib only).

- `rest-yaml /config/ai_usage_rest.yaml` adds the two text sensors `Claude Usage Note` / `Claude All Usage Note`
  (`value_json.claude.<account>.data_note`), then runs `ha core check` + `rest.reload`.
- `dashboard` edits the 4 quota cards of the mushroom dashboard over the supervisor websocket: an extra line
  "from X · N min ago", and after a window reset "reset at ..., no new data since". Backs up before saving and reads
  back afterwards. (Card text is shown to the family and stays Chinese by design.)
- The REST yaml is written to a temp file in the same directory, fsynced, given the original mode/owner, then
  `os.replace`d (a mid-write failure leaves the old file). Right before replacing it re-checks: content byte-identical,
  and both the read fd and the file currently at the path are still the version read at the start (same inode,
  size, mtime/ctime, mode/owner — content alone misses editor rename-saves, in-place rewrites and chmods), and the
  symlink still points at the originally resolved file. On mismatch (including the file being moved away) it does
  not replace and retries with the new version; after 3 consecutive changes it writes nothing and errors out
  (otherwise someone else's save would be overwritten while read-back still reported verified). File editors take
  no lock, so the "check -> replace" instant can still collide.
- Backup = the original actually replaced, always 0600 (copying mode bits would drop ACLs or carry permissions
  widened after the read; restore via sudo), with a unique `O_EXCL` `.bak_<time>[_n]` name; `backup` in the output
  points only at the copy that was really replaced. Backups from abandoned attempts are kept (deleting by path could
  hit someone else's file if the parent symlink was retargeted). Only regular files are accepted, opened with
  `O_NONBLOCK` (so a swapped-in FIFO cannot hang it).
- The dashboard is re-read before saving; if it differs from the first read (someone saved in the UI meanwhile),
  the edit is redone on the new version; after 3 consecutive changes it does not save. HA's save has no If-Match, so
  the "re-read -> save" round trip can still collide — this is the narrowest achievable (the `.storage` copy is
  backed up before saving). A full read-back equal to what was saved is recorded as `readback_matches_saved`; the
  websocket answers ping with pong.

## Host CPU temperature fields

Each `/status` `hosts.<ubuntu|rusty|friday>` carries `cpu_temp_c` (°C, one decimal) and `cpu_temp_error` (null when
read, otherwise the reason). When unreadable, `cpu_temp_c` is always `null` — never 0; values outside (0, 150) also
count as unreadable.

| Machine | How | Failure reasons |
| --- | --- | --- |
| ubuntu (server) | `psutil.sensors_temperatures()["coretemp"]`, max of Package/cores | `no_coretemp_sensor` / `sensors_unavailable: ...` |
| rusty (M4) / friday (M5 Pro) | `macmon pipe -s 1` over ssh (no sudo), `temp.cpu_temp_avg` | `macmon_not_installed` / `macmon_failed` / `ssh_failed` (on ssh failure the other metrics keep their last values, `available=false`) |

Options evaluated: `powermetrics` needs sudo (`sudo -n` prompts for a password on rusty) -> rejected; `macmon` (open
source, MIT, brew bottle, no sudo) -> used as-is rather than writing our own. Rusty / Friday need
`brew install macmon`, tracked in the gideon-hosts deployment registry (`docs/design/deployment-hosts.md`), not
installed by hand. The same macmon sample also yields `gpu_percent` (`gpu_active_ratio` x 100), `gpu_temp_c`
(`temp.gpu_temp_avg`), `gpu_power_w` (`gpu_power`) and `gpu_error`; unreadable -> `null` + reason, never 0.
HA REST sensors for `value_json.hosts.<machine>.cpu_temp_c` are a planned follow-up.

## Registry-driven remote hosts

Every machine in `config/machines.toml` with `usage_metrics = true` and an `ssh` entry (currently rusty and friday)
runs the same collection script over ssh, and `/status` `hosts.<id>` has the same shape. Rusty's target can be
overridden with `RUSTY_SSH_TARGET`; others use the registered ssh alias. An offline host only affects itself:
`available=false`, `error`, `cpu_temp_c=null` + `cpu_temp_error`. To add a host, edit machines.toml and restart pm2.
