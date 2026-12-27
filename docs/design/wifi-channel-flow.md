# Wi-Fi 2.4G automatic channel switching: flow chart and criteria (continued)

> Main page `wifi-channel.md` (background, deployment, literal gateway commands, node health check, choice). This page describes the nodes of `services/wifi_channel/watch.py::WifiFlow`; the chart is reconciled by `services/wifi_channel/test_flow.py::test_flowchart_in_design_doc`.

## Nodes
1. Every 2 minutes (`wifi-channel`, server cron) the graph runs once. Entry `load` reads `state.json`: with `pending` (last round wrote but didn't read back) → `recover` reads back once only, ⛔ no rewrite → push.
2. `collect`: one ssh to each of the three: `wl -i <if> chanim_stats` + `assoclist` + `nvram get wl0_chanspec`, saved to `~/.local/state/gideon/wifi_channel/metrics/<date>.jsonl` (record, logship to Synology, kept 2 years). **All columns** of chanim saved by header (tx/inbss/obss/nocat/nopkt/glitch/badplcp/knoise/idle: non-802.11 noise can be told apart). `nodes`: node health check (below); main router unreadable → stop.
3. `congestion` trigger: in the last `window_min` (10) minutes, **on the current channel** and **after the last switch**, samples where the router's idle<`idle_min` (30) or obss>`obss_max` (40) ≥ `min_hits` (3); not enough → stop (no scan); if this round couldn't switch whatever the score (interval / daily cap; within the revert window the revert limits apply; `auto_switch=false` with the suggestion already pushed) or less than `scan_cooldown_min` (10) minutes since the last scan → also stop, ⛔ no pointless repeated scans (each `wl scan` takes the router off channel).
4. `scan`: `scan_rounds` (3) consecutive `wl scan`+`scanresults`. `scan_check`: each judged alone; neighbour APs (excluding `own_ssids`) < `scan_min_aps` (5; normally 13–14), or a candidate with 0 APs within ±4 while **more than half** of the valid scans of the last `scan_seen_h` (48h) had some (an occasional hotspot doesn't count) → this one is void; valid counts go to `scan_seen` in `state.json` (`scan_seen_keep` kept) and `last_scan_ts`. Valid < `scan_min_valid` (3 = all) → **no scoring or switching this round** (with only 2 the median is either their mean or decided by the worst; better not switch) (result `skipped` + `why=scan_invalid`, log line 「scan 无效」, scan invalid). Staleness = if neighbours really turned off, at most 48h until the new reality is accepted.
5. `score`: neighbour APs, by 20MHz overlap (distance d≤4, weight 1-d/5) × linear RSSI power as load, **median of 3 valid scans** (suppresses a -19 dBm hidden AP seen only once), plus `history_weight` × the router's mean obss on that channel over 7 days. Choose only among `candidates` (1/6/11); switch only if the new load ≤ current × `min_improve_ratio` (0.6) and the absolute difference ≥ `min_improve_abs`.
   **Revert after switching**: within `revert_window_min` (60) minutes of the last automatic switch congestion again ≥ `min_hits`, and the original channel scores better than the new by `min_improve_abs` (tie = no revert) → target = original channel (`state.last_auto`; the revert is marked `revert` and never reverted again, against ping-pong).
6. `limit`: two switches ≥ `min_gap_h` (6h; reverts exempt), per day ≤ `daily_max` (2; reverts count and are limited). dry-run / no target / limited → stop.
7. `auto_switch=false`: `suggest` only pushes "suggest switching to X" (within `min_gap_h` of a pushed one it stops before scanning). `auto_switch=true`: `claim` writes pending first → `write` router `nvram set wl0_chanspec=<ch>; nvram commit; service restart_wireless` (the only write node; records `last_switch_ts` / `switches` / `last_auto`) → `verify` waits `settle_s`, reads back the three channels + client counts (at most 3 reads, **no rewrite**) → `notify` (`executor_push` = notify.owner_push, request_id `wifi-switch-<ts>`). Read-back mismatch = alert, no retry.
8. `--dry-run`: collect once, scan, print scores and whether it would switch; nothing saved, written or pushed.

No checkpoint: a cron run takes tens of seconds and cross-round state is only `pending` in `state.json` (saved before writing = claim); wherever the process dies, the next round judges again from `load`; dying inside `write` (written, not booked), `recover` books `last_switch_ts` / `switches` / `last_auto` when the router reads back the target; ⛔ never re-enter the write node via checkpoint.

<!-- flowgraph:wifi-channel -->
```mermaid
graph TD
    START --> load
    claim --> write
    collect --> nodes
    congestion -.->|calm| END
    congestion -.->|congested| scan
    congestion -.->|limited| END
    limit -.-> suggest
    limit -.->|hold| END
    limit -.->|switch| claim
    load -.->|fresh| collect
    load -.->|pending| recover
    nodes -.->|router_ok| congestion
    nodes -.->|unreadable| END
    notify --> END
    recover --> notify
    scan --> scan_check
    scan_check -.->|invalid| END
    scan_check -.->|valid| score
    score --> limit
    suggest --> notify
    verify --> notify
    write --> verify
```

