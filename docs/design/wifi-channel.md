# Wi-Fi 2.4 GHz congestion monitor + automatic channel switching

## Background
Clients on the 2.4 GHz SSID were dropping in waves. Root cause: channel 10 near the main router (RT-AX88U) was saturated in bursts (chanim obss 51%/87%, idle 4%) while the nodes saw only 24% at the same moment. Topology: main router 10.0.1.1 (`eth6`) + AiMesh nodes Bedroom 10.0.1.50 and Kids 10.0.1.136 (`wl0`), wired backhaul, all 2.4 GHz clients on the main router. Requirement: no fixed channel — monitor congestion and switch automatically.

## Flow (`services/wifi_channel/watch.py`)
1. Every 2 minutes (`wifi-channel`, server cron) one ssh per device: `wl -i <if> chanim_stats` + `assoclist` + `nvram get wl0_chanspec`, written to `~/.local/state/gideon/wifi_channel/metrics/<date>.jsonl` (record; logship ships it to the NAS, kept 2 years).
2. Trigger: in the last `window_min` (10) minutes, **on the current channel**, **since the last switch**, router samples with idle < `idle_min` (30) or obss > `obss_max` (40) number ≥ `min_hits` (3).
3. Channel choice: `wl scan` + `scanresults`; neighbour APs (excluding `own_ssids`) become load by 20 MHz overlap (spacing d ≤ 4, weight 1 − d/5) × linear RSSI power, plus `history_weight` × the router's mean obss on that channel over 7 days. Only `candidates` (1/6/11); switch only if new load ≤ current × `min_improve_ratio` (0.6) and the absolute gap ≥ `min_improve_abs`.
4. Rate limit: ≥ `min_gap_h` (6h) between switches, ≤ `daily_max` (2) per day.
5. Switch (only if `auto_switch=true`): persist `pending` → router `nvram set wl0_chanspec=<ch>; nvram commit; service restart_wireless` → wait `settle_s`, read back channel + client count on all three (up to 3 reads, **never rewrite**) → `executor_push` (notify.owner_push). Readback mismatch = alert, no retry. With `auto_switch=false`: only push "suggest switching to X" (same rate limit).
6. `--dry-run`: sample once, print scores and whether it would switch; no persistence, no write, no push.

## Deployment prerequisite (owner action)
`~/services/wifi-channel/ssh.json`: `{"argv": ["ssh","-F","/dev/null","-n","-T","-o","BatchMode=yes",…,"-i","<key>"]}` (host, `user@ip` and command are appended by the code). The existing audit key `router-conntrack-key` is a forced command `read-conntrack` and **cannot read chanim or write nvram**, so a dedicated key is needed (authorized on all three; router side restricted to wl/nvram reads + nvram write on the main router). Not configured → script rc=2, flagged by service-health.

## Router-side gate and command literals
The dedicated key goes through `/jffs/gideon/wifi-gate.sh` (authorized_keys forced command), which accepts `SSH_ORIGINAL_COMMAND` only on an **exact whole-string match**; a bare `nvram get/set` is always rejected. The code sends exactly these strings (locked by `test_command_literals_match_gate`):
- Collect: `/bin/sh -c 'wl -i <eth6|wl0> chanim_stats; echo ==A; wl -i <if> assoclist; echo ==C; nvram get wl0_chanspec'`; `/bin/sh -c 'wl -i <if> scan'`; `/bin/sh -c 'wl -i <if> scanresults'`
- Switch (main router RT-AX88U only): `/bin/sh -c 'nvram set wl0_chanspec=<1|6|11>; nvram commit; service restart_wireless'`; readback = the collect command's `==C` section plus chanim's current channel.

`auto_switch` is on (brief 2.4 GHz client drops accepted). The executor capability `hosts.wifi_set_channel` (write, enabled) lets a human / the assistant switch channels; verify reads back all three (shares `apply_channel`/`readback` with the automatic path, ⛔ no retry). Manual switches do not update the watcher's `last_switch_ts` (they don't consume the automatic daily cap).

## Node fronthaul client count + node health check
- AiMesh node clients sit on fronthaul interfaces `wl0.1`/`wl1.1` (`front_ifaces` in `config.json`); `wl0`/`wl1` are backhaul and always count 0. The node's 4th command (identical to the gate allowlist, locked by `test_node_cmd_literal_matches_gate`): `/bin/sh -c 'wl -i wl0.1 assoclist; echo ==F; wl -i wl1.1 assoclist; echo ==F; nvram get x_Setting; echo ==X; brctl show; echo ==B; tail -n 400 /tmp/syslog.log'`. **The router-side `/jffs/gideon/wifi-gate.sh` must allow this string first (bedroom and kids), otherwise `denied-command`: the health check is silently skipped and the client count falls back to the legacy measure, no alert.**
- Health criteria (x_Setting ≠ 1 = node LED blue / awaiting pairing / half-reset, treated as a fault): x_Setting ≠ 1; fronthaul interface not in br0; same MAC Disassoc/Deauth ≥ 3 times in 5 minutes (parsed from syslog; Apple Watch power-saving disconnects also match, and the alert text says so); node 2.4 GHz channel ≠ main router (dropped out of AiMesh). A hit → `check_nodes` pushes to the owner via notify (category wifi.channel); the same issue is pushed at most once per `renotify_h` (6h), and again if it recurs after recovering.
- Congestion `trigger_hosts` includes bedroom / kids (sustained congestion on any counts); channels are still only switched on the main router and nodes follow (samples where a node's channel differs from the current one are ignored).

## Not done / follow-ups
- Counting HA "unavailable" waves (optional).
- chanim column meanings: knowledge card `knowledge/gideon-hosts/rt-ax88u-chanim-and-sh-pitfall.md`.

## Off-the-shelf options considered
The router's built-in auto channel (RT-AX88U `wl0_chanspec=0` picked the intermittently saturated channel 10 and ignores burst history); Merlin community channel-scan scripts (scattered maintenance, mixed licences, custom code on the router = larger attack surface); LibreNMS/Zabbix-style monitoring (monitors only, no switching; a whole system for one metric is too heavy). Decision: build it — only the router's own `wl`/`nvram` commands, code on server, nothing custom installed on the router. Built-in auto channel remains the fallback (set back to 0 manually if needed).

## Source of truth and periodic review
Source of truth = the router's `wl chanim_stats` / `scanresults` / `nvram get wl0_chanspec` (read live on every sample); the metrics jsonl is history. Thresholds live in `config.json`; review the congestion share and switch count monthly and tune thresholds if needed.

## Deriving facts that change
Channel quality changes with neighbour APs: no "best channel" is stored; each trigger scans and scores afresh, and obss history only covers the last `history_days`. Interface names (eth6 / wl0) and node IPs are in `config.json`; update them when hardware or IPs change.

## Agent fallback
No model involved: triggering and channel choice are pure code. Router unreadable = skip this round (not treated as congestion); repeated failures are flagged by service-health after `max_silence`. Any readback mismatch only alerts — no retry, no rollback.

## What may change / what to do on failure
May change: firmware updates may alter chanim columns (parsed by header), restart_wireless behaviour, or whether AiMesh nodes follow; thresholds need retuning after ISP/neighbourhood changes. On failure: readback mismatch → alert to the owner; set the 2.4 GHz channel back to auto or a fixed 1/6/11 in the router UI; set `auto_switch` to false to stop automatic switching.
