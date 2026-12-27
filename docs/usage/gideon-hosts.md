# gideon-hosts capability usage cards

> Read at runtime by Elsa / the system bot (injected by code on demand). Format and length are validated by `src/gideon/usagecards.py`; see `docs/design/usage-cards.md`.

## hosts.reachability
- Summary: Which machines are online (TCP)
- Purpose: "Can I reach machine X / the server / the Synology / HA?" Only checks whether ports answer, not service health. For a whole-home view use home.overview; for network security use netsec.status.
- Asks: 「server 在线吗」「群晖连得上吗」「哪几台机器挂了」「HA 那台连得上吗」 (is server / NAS / HA reachable, which hosts are down; TCP port probe only, not ping)
- Params: machine = check just this one (machine id from the machine registry, e.g. server / nas / ha / ubuntu4 / rusty / friday / unraid); omitted = all.
  e.g. {}; {"machine":"nas"}
- Returns: machines[] each with machine / ip / registered_status / reachable (online if any port answers) / ports[] (port / open / ms / error); summary.reachable / unreachable are the two lists.
- Pitfalls: machines without a fixed IP / probe port (the travel MacBook mac) are skipped; not found != offline. Unreachable is expected when registered_status isn't active. Port open != service healthy; repeated connection refusals: re-probe first (often a pm2 upgrade window). Home devices (phones / TVs) live in the network-scan device table, not here.
- Related: gideon-hosts/server-ssh-reach, gideon-hosts/probe-recheck-pm2-window

## hosts.wifi_set_channel
- Summary: Change router 2.4G channel (1/6/11)
- Purpose: Only when Alex explicitly wants a 2.4G channel change (often from a wifi.channel notification thread). Touches only the main router; AiMesh nodes (bedroom / kids) follow. ⛔ Not a first step for slow-network troubleshooting.
- Asks: 「把 2.4G 换到 6 信道」「信道改成 11」「按建议换信道」 (move 2.4G to ch 6 / to 11 / as suggested)
- Params: channel = target channel, only 1 / 6 / 11 (required).
  e.g. {"channel":6}; {"channel":11}
- Returns: channel = target; ssh_rc = router command exit code (restarting wireless drops ssh, rc!=0 doesn't mean it failed); success is judged by readback, e.g. "router ch6 12台 / bedroom ch6 5台 / kids ch6 3台" (台 = clients); succeeded only when all three are on the target channel.
- Pitfalls: write op, held in Feishu until Alex taps the confirmation card; ⛔ don't claim it's changed. Changing channels briefly drops 2.4G clients. Channels outside the candidates fail. Receipt unknown / readback mismatch = outcome unclear: ⛔ don't retry, show Alex the raw readback. Replaying the same request_id returns the original receipt.
- Related: gideon-hosts/rt-ax88u-chanim-and-sh-pitfall, gideon-hosts/wifi-gate-exact-string-whitelist, gideon-hosts/aimesh-node-health-syslog

## home.overview
- Summary: Whole-home overview incl. indoor temp
- Purpose: "How's the house / anything wrong?" overview; also "what's the temperature at home" (indoor_temperature). For details call the parts: hosts.reachability, nas.health, ubuntu.containers, android.checkin_status, ha.presence, netsec.status.
- Asks: 「家里一切正常吗」「家里几度」「给我个家里概览」「有什么要注意的」 (all ok at home? indoor temp? overview? anything to watch?)
- Params: No params.
  e.g. {}
- Returns: sections = raw result per part (hosts / nas / ubuntu4 / android / presence / indoor_temperature / netsec); attention[] = items needing attention (⚠ = problem, 「注意」 (note) = reminder); ok = no ⚠; unreadable{part: error} = part couldn't be read. Indoor temperature: sections.indoor_temperature.temperatures[] (thermostat current_temperature; value null = unreadable).
- Pitfalls: one unreadable part doesn't fail the rest; ⛔ never report an unreadable part as healthy or broken, say it couldn't be read. Indoor temperature comes only from thermostats; ⛔ never use device / car / outdoor sensors as room temperature.
- Related: None

## netsec.status
- Summary: Home network security scan status
- Purpose: Is the network safe, scan alerts, protection services, threat feed. Call it first for follow-ups in netsec.risk / netsec.minor notification threads. Which device a name / IP belongs to is in the scan device table (devices.json / latest.json, via read_evidence_file), not in this result.
- Asks: 「网络安全吗」「刚才那条告警是什么」「巡检还在跑吗」「10.0.1.x 是什么设备」 (network safe? that alert? sweep running? what is 10.0.1.x?)
- Params: No params.
  e.g. {}
- Returns: age_min = minutes since the last round (>15 = scanner stopped); alerts[] (kind / level / summary); services{name: state}; probes_pass / probes_total = service checks passed; threat_feed (status / age_hours); triage.queued = alert batches awaiting investigation; findings[] summary, ok = no ⚠.
- Pitfalls: a scanner fault (stopped / backlog) is an ops problem, ⛔ not an attack; random-port listeners on tailscale0 are not a risk; a stale threat feed: distinguish late upstream publishing from our fetch breaking.
- Related: gideon-hosts/netsec-self-failure-ops, gideon-hosts/netsec-tailscale-listeners, gideon-hosts/threat-feed-upstream-late, gideon-hosts/netsec-push-plain-card

## hosts.pkg_upgrade
- Summary: Upgrade a package on rusty / server
- Purpose: When Alex wants software upgraded on a machine, or for upgrade tickets ([upgrade-watch …]), actually run it here first; brew on rusty works over ssh, ⛔ don't assume a GUI terminal is needed; involve Alex only if the result says a human is needed.
- Asks: 「把 rusty 上的 gh 升一下」「server 的 gh 升到 2.105.0」「ffmpeg 升到 9(跨大版本,我同意)」
- Params: machine = rusty / server (required); package = installed package name (required); target = target version, no-op if already met; allow_major = true only if Alex approved a major-version jump.
  e.g. {"machine":"rusty","package":"gh","target":"2.105.0"}; {"machine":"server","package":"gh"}
- Returns: action = already (no-op) / upgraded / timeout / update_changed (not upgraded but brew update changed installed packages, listed in changed; unknown goes to a human); before / to / after / rc / log_tail; non-empty needs_human = really needs a person. Receipt verify: installed = version read back, next = next step. failed with a message starting "needs a human" = Alex runs the command in it; other failures = nothing changed (major jump, in use, formula behind target); say so.
- Pitfalls: write op, held in Feishu until Alex taps the confirmation card; Alex only; node / pm2 are in dev-harness (theirs until it goes dormant), not upgraded here; unknown = ⛔ never rerun (not even with a new request_id), only read back; on server only gh has passwordless apt; other packages = "needs a human" with the command.
- Related: gideon-hosts/pkg-upgrade-ssh-first

## mcpgw.kill
- Summary: Kill switch for the public MCP endpoint
- Purpose: Emergency shutdown of gideon.home.example/mcp (Grok / Muse call Gideon through it). Mainly triggered by the system bot's 「🛑 关闭公网入口」 (shut public entry) card button; Alex only; afterwards every request gets 403.
- Asks: 「把公网入口关了」「关掉 MCP」「Grok 那个入口先停掉」 (shut the public entry / MCP / Grok's entry)
- Params: if_not_resumed_since = optional click time (ns); skip if someone resumed on the server after it (used by the button / restart catch-up, rarely in chat).
  e.g. {}; {"if_not_resumed_since":1762600000000000000}
- Returns: killed = kill flag present; http = status code from the local gateway. succeeded only if read-back shows killed=true and http is 403 or connection refused (not running); serving = gateway running.
- Pitfalls: write op, held in Feishu until Alex taps the confirmation card; ⛔ there is no "resume" here: reopening is only Alex running bin/gideon-mcp resume on the server; failed with 「已被恢复覆盖」 (overridden by resume) = someone resumed after the click, honoured; if unclear, killing is idempotent: Alex can tap again, or ssh server and run bin/gideon-mcp kill.
- Related: gideon-hosts/public-mcp-killswitch-probe
