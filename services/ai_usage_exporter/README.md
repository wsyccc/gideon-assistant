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
- 5-hour and 7-day quota usage for the two Claude Code accounts `claude` and `claude_all` (**all read from the account pool's `usage_read`**, see below; each machine's statusline push is forwarded to the pool's `usage_report`);
- the number of active local sessions of the two accounts (real processes + transcripts, see below).

## Where quota numbers come from (everything through the account-pool interface; the exporter touches no local credentials)

- **Read**: `claude.<account>` in `/status` = the pool's `usage_read family=claude` (`poolclient.usage_read`, 5 s cache; server needs `~/.config/model-accounts/mcp.key` and the account table) mapped to the old keys (`rate_limits.five_hour / seven_day`, `data_note`, `plan`, `line`, reserve line `reserved` / `reserve_note` "到保留线(留给 owner)" (reserve line reached, kept for owner); ⛔ never "used up", ⛔ no comparing with 90 itself). Detection / reset judgement / staleness labels are the pool's business; the exporter does not judge them again.
- Top-level `model_accounts` / `credit_lots` are still the pool's `pool_status family=board` (including the API keys' `credit_est.lots[*]`); `usage_pool` = whether this pool read worked (`{ok, error, generated_at}`). When unreadable, `claude.<account>.source = unavailable`, `data_note` says "号池读不到:…" (pool unreadable), `/status` does not 500, ⛔ no fallback to old local snapshots.
- `pool_accounts` = `{error, accounts:[{name, family, enabled, usable, retire_at, login_ok, retiring}]}` (the pool's `account_list`, asked by a background thread every 60 s; `/status` only reads the result and never waits for the pool. On a failed read or no update for over 180 s only the reason is given, not the old list; right after start it shows "还没读到" (not read yet); independent of whether `usage_read` worked. The account column of the HA "Gideon 模型" panel reads it; ⛔ no login-reason text, it contains token fingerprints).
- **Report**: after a machine's statusline pushes to the exporter's `POST /claude`, `accept_push` validates (login email required, windows accept finite numbers only, older than 8 days rejected, numbers older than 5 minutes not forwarded, diagnosed as "stale (N s old)") → `poolclient.usage_report(machine, rate_limits, login_email)`; the pool identifies the account by email and books it (`usage_report` has no capture-time / org parameter: the pool books by arrival time and rejects an email matching more than one account). Unrecognized (`recorded: 0`) = rejected with 409; pool unreachable = 503; auth / tool error = 502 (the pusher backs off and resends, reason in `claude_push`). Forwarding timeout 2 s (below the pusher's `ship_local` 3 s). Too-old pushes get 200 "stale" (the pusher records them as sent and does not resend; the next render brings new numbers). A pusher clock more than 5 minutes behind the exporter takes this path too, and the diagnostic shows the gap. The exporter stores no quota, identifies no account and keeps no identity cache locally.
- Removed: reading `~/.claude*/.credentials.json`, calling Anthropic's OAuth usage / profile / code sessions endpoints, the Rusty fallback script, the local snapshots `data/claude_usage.json` / `claude_identity.json`, `claude_poll`, the `claude_sessions.*.anthropic_*` diagnostic fields (cloud session counts need a token and are no longer queried). Lock: `tests/test_ai_usage_exporter.py::test_nothing_in_gideon_reads_local_claude_credentials_or_official_usage_api`.
- `data/claude_usage.json` and `data/claude_identity.json` left by old deployments are no longer read and can be deleted by hand.

Statusline pushes (`claude_statusline.py`):

- `install_statusline.py` writes the statusline command into each machine's `~/.claude` / `~/.claude_all` `settings.json`: any existing command (e.g. the dev harness's
  `usage-wrapper.sh`) is kept verbatim as `--inner '<original>'`, receives the same stdin and still renders; ⛔ its files and telemetry are never modified.
- Each push carries **who is logged in to that config dir** (`oauthAccount` email + uuid in `.claude.json`); the pool identifies the account by email,
  ⛔ not by directory name (server's `~/.claude_all` statusline once said `claude`, putting team-account numbers onto the personal account). Unrecognized by the pool → rejected.
  If the session environment has `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN`, the quota belongs to that token's account, which
  `.claude.json` cannot prove → the pusher only reports "unprovable" and sends no numbers (the reason is visible in `/status` `claude_push`).
- Sending: a background subprocess, so the statusline never stalls; sends on change, otherwise re-sends every 5 minutes (so "N min ago" stays truthful); failures back off 30 s → 10 min.
- The `--inner` command's stdin / stdout go through temp files and only the command itself is awaited, ⛔ no pipe waiting for EOF: the dev-harness wrapper puts telemetry in a background subshell
  (`( … ) & disown`, inheriting stdout), so a pipe would block the statusline until it finishes. After 8 s only the command itself is killed (what it printed is still shown), ⛔ not the process group (background telemetry completes).
- Pending payloads are kept per config dir (token-authenticated sessions separately, ⛔ so their "unprovable" never overwrites a logged-in session's numbers); every render records its capture time,
  and an older render that gets the lock late leaves the pending payload alone; while the same numbers are backing off / in flight, later renders only refresh its capture time. The ssh relay only accepts the JSON line the relay itself prints
  (`ok` / `status: rejected`); a wrong-interpreter exit 3 or a fallback exit 0 count as failures and back off; an exception inside `--relay` exits 1.
- Only finite numbers are accepted: `json.loads` reads `1e999` / `Infinity` as inf and `NaN` as nan; a percentage outside 0–1000 or a non-finite `resets_at` / one beyond year 3000
  is treated as absent (`finite_epoch`, the same function for pusher and exporter), ⛔ one bad record must not get into the pool or break `/status`.
  On server the pusher POSTs directly to `127.0.0.1:8765/claude`; other machines hand the record via `ssh server-remote` to
  `claude_statusline.py --relay` on server, which POSTs it (8765 is open only to HA; the push token never leaves server).
- "Usage after a reset is not guessed" once a window passes its reset time is the pool's judgement (`null_reason`: "已于 … 重置,之后没有新读数" (reset at …, no new reading since)), passed through by the exporter.
- Dashboard note `claude.<account>.data_note`: "来自号池 · 12 分钟前" (from the pool · 12 min ago); after 6 hours it adds "之后没有新会话数据" (no new session data since); with no reading in the pool →
  "号池暂无数据:在装了状态栏推送的机器上开一次 Claude 会话就会更新" (no data yet; open a Claude session on a machine with the pusher). This is information, ⛔ not an alert, never pushed.

### Existing options evaluated

- Candidates: (1) Claude Code's built-in statusline stdin `rate_limits` (official, free, no network, no credentials); (2) the dev harness's
  `claude-team-telemetry/statusline/usage-wrapper.sh` (writes only a local `usage-team.dat` for its own scanner, not handed to us, ⛔ not ours to change);
  (3) community statuslines such as ccstatusline / ccusage (MIT, display only, no pushing); (4) keep querying the OAuth usage endpoint (persistent 429s for subscription accounts, needs token refresh; removed, quota reading belongs to the pool).
- Security: a push carries only two percentages + reset times + the login identity (email + uuid), ⛔ no token; remote machines relay over the existing `ssh server-remote`
  (BatchMode), 8765 is not exposed to the LAN; the push token lives only on server.
- Decision: use (1) directly, adding identity, background sending and the ssh relay to the existing `claude_statusline.py` (the custom part is only transport), the exporter then forwards to the pool; keep (2) (3) verbatim as `--inner`.

### Per-machine setup (`install_statusline.py`)

| Machine | Install | Pusher location | Transport |
| --- | --- | --- | --- |
| server | `bin/gideon-python services/ai_usage_exporter/install_statusline.py --host server --apply` | `~/services/ai_usage/claude_statusline.py` (symlink into the main clone, autosynced with main) | local POST |
| rusty | on server: `... install_statusline.py --host rusty --target rusty --apply` | copied to `~/.local/share/gideon/ai-usage/` | `ssh server-remote` |
| mac | in the mac's Gideon clone, after `git pull`: `bin/gideon-python services/ai_usage_exporter/install_statusline.py --host mac --apply` | same (copied) | `ssh server-remote` |
| friday | not installed: neither dir has a login identity (`oauthAccount` empty; runs on a setup-token), so pushes could not prove the account | — | — |

Without `--apply` it only checks; `--uninstall` restores the original command verbatim. It backs up to `settings.json.bak-gideon-<time>` before writing and reads back afterwards; reruns are idempotent.
Remote runs (`--target`) print the full report even on a non-zero exit (`remote_exit` + per-dir changed / backup location), so when one dir succeeds and another fails you can see which was changed;
only `--apply` requires the remote pusher to match the repo (`pusher_matches_repo`); a missing or old pusher is not a failure for uninstall / check.
Installers editing the same settings.json are mutually exclusive: the lock is on the directory of the symlink-resolved real file (`~/.claude` and `~/.claude_all` symlinked to one
file still exclude each other; locking only each config dir would not, both would pass the comparison and overwrite each other). After locking it resolves again and checks the directory inode; a retargeted symlink,
a replaced or temporarily missing directory, or a path the kernel cannot resolve (`missing/..`, which realpath folds lexically) → wait briefly and relock on the new one (after 3 failures: a dir that never appears is reported as
FileNotFoundError, otherwise "changing"). Read, temp file, replace and cleanup all go through the locked dir fd (⛔ not by path, no re-resolving the symlink), so swapping directories around cannot get a write into an unlocked one.
If settings.json changed between lock and read or between read and replace (Claude Code saving settings), the symlink was retargeted (even to identical content) or the locked dir was swapped
→ that dir records a problem and ⛔ nothing is written (not even "no change needed" is reported). An unreadable real directory (write + enter only) cannot be locked → the missing read permission is reported, nothing written.
A symlinked settings.json is written through to its target; backups are created exclusively. Before installing, server checks that the symlinked pusher matches the copy next to this installer and changes nothing otherwise
(pull the main clone and run from there). A read / write error on one dir is recorded on that dir only; the report stays complete.
After changing the pusher, rerun the install (copied pushers only update then); `claude_push.<machine:dir>.pusher_outdated` true in `/status` means a rerun is due.
New Claude Code sessions pick it up (open ones may need a restart).

## Account identity (prevent the two accounts' usage from mixing)

`claude` / `claude_all` are only **config directory names**; same-named directories on two machines are not guaranteed to be logged in to the same account (Rusty's `~/.claude_all` was once logged in to `alex@example.com` while server's was the team account).
So every push is handed to the pool to identify by **login email**, not by directory name; the dashboard accounts = `claude:claude` / `claude:claude_all` in the pool's account table (the expected email is registered in the pool, see `account_list`).
When the pusher cannot prove identity (sessions authenticated by `CLAUDE_CODE_OAUTH_TOKEN` or another token) it sends no numbers and only leaves the reason in `/status` `claude_push`. Emails the pool does not recognize are rejected: better no data than someone else's numbers.

`claude_sessions.*.active` is attributed by directory name, so same-named directories on both machines must be logged in to the same account, or session counts get mixed too. The exporter cannot guard this; only consistent logins can.

## No token refresh, no credential reads, no login nagging

The exporter ⛔ never reads any `.credentials.json` / `.oauth-token`, ⛔ never calls the token refresh endpoint or Anthropic's official APIs, ⛔ no longer pushes "quota panel credential · log in again".
Each machine's CLI refreshes its own login when it is used; credentials and quota detection belong to the pool.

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

`usage_pool` says whether this pool read worked; `claude_push` is the latest statusline push per machine (forwarded to the pool / rejected / unprovable identity, with reason).

`claude_sessions.*.active` counts real Claude processes by their transcript's last update: the process must still
exist and its transcript must have been updated in the last 5 minutes. This covers interactive and `claude -p`
sessions while excluding processes idling at the prompt. Ubuntu scans locally; Rusty is scanned from Ubuntu over
SSH; the active window is tunable via `CLAUDE_SESSION_ACTIVE_SECONDS`.

Other Macs without SSH access from Ubuntu must run `session_reporter.py` to report to `/sessions`; reports older than 30 s are dropped from the aggregate.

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
      # quota read by the studio's Claude / Codex / agy cards (attributes = quota.accounts)
      - name: "AI Quota"
        unique_id: ai_usage_quota
        value_template: "{{ 'error' if value_json.quota.error else 'ok' }}"
        availability: "{{ value_json.quota is defined }}"
        json_attributes_path: "$.quota"
        json_attributes:
          - accounts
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

### Quota display: two places read the same `quota`

`quota = {error, accounts:{account id:{family, name, windows:[{key, label, used, text, reset_at, read_at}]}}}` in `/status`
comes from the pool's `usage_read` (the subscription accounts of all three vendors, no API keys). The HA "Gideon 模型" panel and the studio card only lay out this one copy, ⛔ neither computes usage itself:

- `text`: "已用 N%" (N% used; old readings marked separately) / "这个号没有 5 小时窗" (this account has no 5-hour window) / "重置后还没有新读数" (no new reading since reset) / "还没有读数:原因" (no reading yet: reason). Always **used**, matching the official usage page.
- No 5-hour window: with a reading, always show the reading; otherwise only two things count — the plan registration (`PLAN_NO_WINDOWS`, currently only `claude-ultra` = the former Max 20x; if the pool row carries
  `no_windows` that wins), or a codex account that never had a 5h record and whose 7d came from a full app-server read (source X1; the pool ledger keeps the latest per account × window × source
  and is not cleaned, so a 5h key read once stays forever; a failed full read goes into the `all` window, and it still counts when the 7d percentage is cleared after a reset; when that 7d cell is marked old it says "…(旧读数)" (old reading) with the read time — the account may have changed plans).
  One failed read / expiry without a new reading ⛔ is not "no window"; after a plan change the old 5h key in the ledger needs the pool to declare `no_windows`.
  A cell without a reading borrows the failure reason of the `all` window (agy with no window cell at all gets 5h / 7d filled in with the reason).
- Reserve line: a cell carrying `reserved` says "到保留线,留给 owner" (reserve line, kept for owner) there; with only `reserve.reserved` on the account it goes on the window it names (none named = all).
- "read N minutes ago" is computed by the display from `read_at` (the pool's `captured_at`), bucketed like `age_text`; written as text into an attribute it would make the HA recorder store a copy every minute.
- agy's windows follow the columns the pool gives (Gemini / Claude/GPT × 5 hours / 7 days).

`ha_usage_cards.py` runs on the HA host (`sudo python3`, stdlib only): `rest-yaml /config/ai_usage_rest.yaml` adds
`Claude Usage Note` / `Claude All Usage Note` ("来自号池 · N 分钟前" on the card column titles) and `AI Quota` (`sensor.ai_quota`), then
`ha core check` + `rest.reload`; `dashboard` edits the "AI 额度" column of the mushroom-dashboard over the supervisor websocket: the 4 Claude cards get a new template,
Codex / agy each get one whole-family card (accounts follow the pool, not hard-coded), read back after saving. Without that column or the 4 cards nothing is saved. Whole-family cards are recognized by
`{# gideon:quota-family <family> #}` in the template (still recognized after renaming / moving / changed filter quotes, ⛔ do not delete the `gideon:quota` comment in the template); hand-made cards without this script's marker
are left alone. The backup is taken before the "re-read before saving" (`backup` in the output, unique name, 0600) and saving happens only if the re-read passes, so what is backed up is the version being replaced (content taken
from the config read from HA, not the possibly lagging file on disk; the wrapper follows the `.storage` file. Restore = save the backup's `data.config` back via `lovelace/config/save`,
⛔ do not overwrite `.storage` while HA runs); null when nothing needed changing. It first checks that `sensor.ai_quota`
is an enabled REST sensor `ai_usage_quota` in the entity registry, currently `ok` / `error` with an `accounts` attribute; renamed / suffixed / disabled / without data → not saved;
after saving it checks again, and records `verified: false` if that fails.

The REST yaml is written to a temp file in the same directory, fsynced, given the original mode / owner, then `os.replace`d (a mid-write failure leaves the old file). Right before replacing it checks again:
content byte-identical, and both the read fd and the file now at the path are still the version read at the start (same inode, size, mtime / ctime, mode and owner — content alone misses an editor's rename-save,
in-place rewrites and chmods), and the symlink still points at the originally resolved file. On mismatch (including moved away) it does not replace and retries with the new version; after
3 consecutive changes it writes nothing and errors out (otherwise someone else's save would be overwritten while read-back still reported verified). File editors take no lock, so the instant between "check → replace"
can still collide. Backup = the original as read (the one actually replaced), always 0600 (copying mode bits would drop ACLs or carry permissions widened after the read; restore via sudo),
with a unique `O_EXCL` `.bak_<time>[_n]` name; `backup` in the output points only at the copy really replaced; backups from abandoned attempts are kept (⛔ deleting by path: a retargeted parent symlink
would delete someone else's file). Only regular files are accepted, opened with `O_NONBLOCK` (⛔ no hang if swapped for a FIFO). The dashboard is re-read before saving; if it differs from
the first read (someone saved in the UI meanwhile) the edit is redone on the new version, and after 3 consecutive changes it does not save; HA's save has no If-Match, so the "re-read → save" round trip can still collide,
which is the narrowest achievable. A full read-back equal to what was saved is recorded as `readback_matches_saved`; the websocket answers ping with pong.

## Host CPU temperature fields

Each `/status` `hosts.<ubuntu|rusty|friday>` carries `cpu_temp_c` (°C, one decimal) and `cpu_temp_error` (null when read, otherwise the reason).
When unreadable, `cpu_temp_c` is always `null`, ⛔ never 0; values outside (0, 150) also count as unreadable.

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
