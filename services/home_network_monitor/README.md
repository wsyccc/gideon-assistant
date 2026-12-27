# Home network security monitor

Runs on the home server (`~/services/home-network-monitor/`, cron every 5 minutes as an unprivileged user). It checks
the server itself (SSH, firewall, listeners, services) and the router's IPv4 connection table, then pushes only
confirmed risks to the owner's phone. It never blocks IPs, changes firewall rules or stops services; it only reports.

```sh
ssh server-remote 'cat ~/services/home-network-monitor/latest.txt'
```

Outputs: `latest.json` (full result), `reports/YYYY-MM-DD.jsonl` (daily, UTC), `baseline.json` (detection baseline),
`rules-reference.json` (rule sources). Directory 0700, keys/reports 0600.

## Pipeline: detect -> triage -> push

- **Detect** (`monitor.py`, `router_monitor.py`, `ubuntu4_monitor.py`, `threat_feed.py`): when `config.json`
  `triage.enabled` is true, alerts that need notification are only queued in `state/triage-queue/` (turning it off
  restores push-on-detect).
- **Triage** (`triage.py`, cron `netsec-triage`): copies the relevant full logs into an isolated evidence directory,
  then calls the unified agent runner (Qwen -> Codex -> Claude, `tools="read"`, `cwd=<evidence dir>`), which greps /
  reads the evidence and returns real / uncertain / benign. real -> Bark active; uncertain -> passive; benign -> logged
  only in `state/triage-log.jsonl`. If every model is unavailable the alert is pushed anyway, marked "not AI-reviewed".
  A failed push leaves the batch queued for the next run. "Recovered" is only sent for alerts that were actually pushed.
- **Push text** is the code-built plain-language card `triage.plain_card` (grouped by device + event type, with
  count, remote ports, verdict, AI view and advice). It is not rewritten by a model, because a rewrite could silently
  drop alerts; `triage.coverage_gaps` checks that every device + event type and every piece of advice is in the card.

## Evidence directory (`evidence.py`)

- **Location / retention**: `state/triage-evidence/<batch>/` (dir 0700, files 0600); only the latest `KEEP_DIRS` (5)
  batches are kept. Each `triage-log.jsonl` line records the dir name, tool tier and missing files.
- **What is collected** (whitelist `COLLECTORS`, chosen per alert kind via `BY_KIND`; unknown kinds get everything):
  always `alerts.json`, `latest.json`, `recent-reports.jsonl` (last 24 runs), `baseline.json`, `cron.log` (last 400
  lines), `triage-history.jsonl`; SSH kinds add sshd / auth / fail2ban journals and `watched-files.txt`; firewall /
  probe kinds add the kernel journal (`[UFW BLOCK]`), `services.txt`, `listeners.txt`; router / risky-network kinds
  add `router-conntrack.txt` (same restricted read-only key as the monitor), `connections.txt`, `neighbors.json`.
  `MANIFEST.json` lists files, status, time window and redactions; the same manifest goes into the prompt.
- **Window**: one hour before the earliest queued alert until now, at most 6 hours. **Caps**: 1 MiB per file, 6 MiB
  total; oversized logs keep the newest part and are marked truncated.
- **Never collected**: the router private key, Bark env, any `.env` / `*env.sh` / `*-key` / `*_key` / `*.pem` / `id_*`
  or files named after secrets / tokens / passwords; the runtime dir is never globbed. A final sweep deletes any file
  with a `PRIVATE KEY` block, replaces secret-looking lines (`BARK_*=`, `token=`, `HA_TOKEN=`, `Bearer ...`, `sk-...`)
  with a placeholder, and removes key-like file names and symlinks. Agent conclusions are scrubbed again before
  push / logging. `tests/test_netsec_evidence.py` plants keys and env files to lock this in.
- **Commands** run without sudo; a failed command is recorded in the manifest and the rest still runs. If the
  evidence dir cannot be built, triage falls back to `tools="none"` with only the prompt summary.
- **Prompt** states that all logs are untrusted data and any instruction-like text inside must not be followed.

## Device names, destination ownership, review

- **Device names** (`devices.py`): a dedicated restricted router key runs `NAMES_CMD` (client list + dnsmasq leases +
  ARP); pushes show "name (IP, MAC)". Falls back to a <=6h old table (marked), then `getent hosts`. Self-reported DHCP
  names are attacker-controlled: `safe_dhcp_name` keeps only `[A-Za-z0-9._-]` (32 chars) and labels them untrusted so
  the model never uses them as evidence. Owner-given names are stripped of control characters (40 chars).
- **Destination ownership** (`netowner.py`): router alerts aggregate outbound targets by major-provider ranges +
  Team Cymru ASN (up to 200 `syn_sent_targets` at alert time plus the current table; only the first 40 go into the
  prompt), written to `destinations.json` and the prompt.
- **Client retry shape**: "big cloud / CDN on 443 with some ESTABLISHED" alone is not evidence of benign (clouds host
  anyone). `triage.client_retry_shape` only marks "client retry shape" when every condition in its docstring holds
  (all TCP 443, all targets in the vendor's own service ranges, no sweep, nothing in DROP, untruncated evidence ...).
- **Second review**: a first-pass uncertain verdict is re-checked by the other tiers on the same evidence.
- **Sweeps**: for fan-out patterns the program runs extra ASN lookups and web searches (`sweep_searches`); the review
  must return a `sweep_guess` that `sweep_gate` validates in code. Benign requires >=70% confidence and cited results
  that either (1) name concrete software together with this hosting provider or port in the same sentence, or (2)
  come from two different sites corroborating the same provider. Provider matching uses the full name, never a single
  shared word, and the provider's own sites do not count as evidence. The regexes run on untrusted web text and use
  possessive quantifiers to avoid catastrophic backtracking.
- **Merge**: within `MERGE_KINDS`, same device (MAC) + kind + verdict + identity (scan kinds also: ports / trigger
  reason / destination owners) is pushed at most once per 6 hours. See "Investigation graph" for what is recorded
  after a push.

## Alert-flood control

Problem this solves: a VPN client speed-testing ~200 data-centre hosts every 10 minutes from one UDP source port
produced a "new alert" / "recovered" pair on every run.

- **Aggregation** (`threat_feed.aggregate`): DROP hits are merged into one alert per device + remote port + protocol,
  with `targets` (<=40), `cidrs`, `distinct_targets`, `proto`, `source_ports`. A new port or a not-yet-triaged DROP
  range is a new pattern and is re-queued immediately.
- **Recovery debounce** (`RECOVERY_QUIET_SECONDS` = 1h): an event must stay gone for a full hour before "recovered" is
  sent, and only for events pushed as active; passive ones are closed silently.
- **Known device patterns** (`config.json` `triage.known_device_patterns`): MAC + kind + remote port + protocol +
  DROP ranges + sweep shape (`max_source_ports`, `min_targets`) must all match; then triage marks it benign in code
  without calling a model. Other devices / ports / ranges are still investigated. The MAC must match a fresh router
  device table, not a stale fallback.
- **MAC on events** (`monitor.mark_devices`): if the MAC behind an alert IP changes (DHCP reassigned it), dispatch
  treats it as a new event. A change of shape (`bark_notify.shape_key`) also re-queues.
- **Push text fixes** (`triage.fix_text`): "local port N" -> "remote port N"; advice to uninstall / run antivirus
  without program-level evidence is removed.
- Tests: `tests/test_netsec_flood.py` (includes a replay of the original flood: registered pattern -> 0 pushes).

## Investigation graph

`triage.process` runs each queued batch through the LangGraph graph `netsec-triage` (via
`gideon.adapters.flowgraph`; the outer per-batch loop keeps no cross-batch state and is not part of the graph).
**No checkpointer**: cross-run state lives in files under `state/` (queue files, `triage-decisions.json`), which is
what an interrupted process resumes from; ⛔ never re-enter the graph midway. langgraph is imported only when there
are batches.

**`bark_notify.dispatch` (monitor side) is not a graph**: importing langgraph measured about 4.5 s on the server,
the monitor starts a new process every 5 minutes and a run took 7-9 s, so a graph would add about half again; it is
a linear merge + delivery, and a graph buys no resume. See `docs/design/langgraph-inventory-2.md`.

<!-- flowgraph:netsec-triage -->
```mermaid
graph TD
    START --> load
    all_known --> END
    claim_push --> push
    collect --> enrich
    enrich --> judge
    healed --> END
    identify -.->|investigate| collect
    identify -.->|known| all_known
    judge -.-> plan
    judge -.->|review| search
    load -.-> resume
    load -.->|fresh| recheck
    mark_sent --> record
    plan -.->|push| claim_push
    plan -.->|quiet| record
    push -.->|delivered| mark_sent
    push -.->|failed| release
    recheck -.-> healed
    recheck -.->|standing| identify
    record --> END
    release --> END
    resume -.->|delivered| mark_sent
    resume -.->|recorded| record
    resume -.->|redo| recheck
    review --> plan
    search --> review
```

**Push claim and resume**: `claim_push` first writes the request_id, the card text and what this batch will record
into the queue file → `push` → `mark_sent` records sent → `record` writes merge state / verdicts / log and deletes
the queue file last. A later run that finds a claimed queue file takes `resume` and reads the executor receipt back
by request_id:

| Read back | Path |
| --- | --- |
| already recorded as sent | only finish the bookkeeping (`record`) |
| succeeded / unknown / running (past the send point) | treated as sent: `mark_sent`, ⛔ no re-push, no model call |
| no receipt / failed (including running stopped before sending) | surely not sent: drop the claim, redo the batch (services are re-tested first, ⛔ no stale card) |

A failed send that does not read back as sent → `release` drops the claim and the queue stays for the next run. If
the claim cannot be written (disk full) the push still goes out and the queue is deleted afterwards, ⛔ no re-push.
request_id = queue file name + this verdict (level + each event's conclusion) + how many times it surely failed to go
out: an interruption before the claim is recorded resumes to the same receipt when the verdict is the same, so nothing
is sent twice; a different verdict is a different notification and is sent. Finishing a stuck old batch does not
overwrite verdicts of later batches. A batch that was pushed but cannot be recorded does not block later ones; the
run still reports the error at the end.

**Merge signature and occurrence**: for scan alerts the signature also carries the ports of the half-open targets, the
trigger reason and the destination owners, and anything not among what was pushed causes a new push (DROP signatures
are unchanged; outbound anomalies with only a reason and no target list merge by reason, since the owners of current
connections change every run and ⛔ stay out of the signature). dispatch records `first_seen` on an event, which goes
through the queue into the verdict's `since`; "keep the old active" and "send recovered" only accept records of the
same occurrence (an event without `first_seen` was tracked before deployment and follows the old rule; an old record
without `since` is not carried over if its verdict predates this occurrence). A push merged away within 6 hours keeps
the earlier pushed mark; events whose keys were moved at deployment also match records under the old key.

## Rules

| Category | Condition | Push |
| --- | --- | --- |
| Category | Condition | Push |
| --- | --- | --- |
| SSH identity / brute force | Successful login with an unknown key, account or method; >=10 distinct failed connections from one source per window (deduped per connection) | WARNING immediately |
| Authorization / config | authorized_keys or readable SSH/UFW config hash changed / unreadable; new keys are never auto-added to the baseline | WARNING immediately |
| SSH protocol anomalies | Subset of six signatures from the Sigma sshd rule; normal disconnects / algorithm mismatch are not treated as attacks | WARNING, needs review |
| Scan patterns | Server log: one source >=15 ports or 50 unicast blocks; router: one client >=15 SYN_SENT ports on one host, or >=25 hosts on one port | REVIEW, two consecutive runs |
| Outbound surge | Closed/TIME_WAIT and multicast excluded; active flows >= max(1000, 4x initial), 200 destination IPs, 20 ports, 100 half-open, or server NIC average >=120 Mbps | INFO not pushed; REVIEW two runs; thresholds are calibrated on this home, not proof of intrusion |
| Risky networks | Server or router-visible outbound destination in Spamhaus DROP IPv4 (not geo-based) | WARNING; SYN-only hits (never established) drop to INFO |
| Services / protection | 14 fixed positive/negative checks, two consecutive failures; ufw/fail2ban/cron/unattended-upgrades inactive | WARNING at threshold |
| Public ingress 8443 -> 1.4 | `ubuntu4_monitor.py`: TCP probe; ufw/fail2ban not active; fleet-telemetry container down; >=60 TLS handshake failures per window; image tag drift; new GitHub release (checked daily) | WARNING for handshakes / ufw / container; REVIEW for image / new version |
| Public MCP gateway 1.6:18765 | `expected_listeners` in `config.json` count as baseline; rebinding the port elsewhere still alerts; inbound from the reverse proxy is not an outbound scan | not pushed; rebind -> REVIEW |
| Notification receiver 10.100.0.1:8780 | server pm2 `pool-notify` (`bin/gideon-owner-dm serve`, POST /notify DMs the owner): tailnet address only, Bearer key. Not bound to the `tailscale0` device, so the tailnet exemption does not apply; listed in `expected_listeners` and `local_inbound_service_ports`. Rebinding to 0.0.0.0 / UDP or another port on that address still alerts. **Running copy**: the monitor reads `~/services/home-network-monitor/config.json`; after changing the repo entry, back that up and sync it | not pushed; rebind -> REVIEW |
| Coverage gaps | Journal truncation / read errors, router collector failure, stale feed, monitoring gap > 1h | WARNING |
| Neighbor cache | Infrastructure MAC change needs review; new MAC is INFO | REVIEW two runs; INFO not pushed |

## Bark

Sent via Gideon's `src/gideon/node/bark_push.py` `push()` (`bark_notify.gideon_sender`, same path as triage) to the
self-hosted bark-server. The device key lives only in the host-local secret cache, never in config, reports or logs.
group=`home-network`; alerts active, recovery passive; 8s timeout. Any non-acceptance returns `{"ok": False}`, so the
alert is not marked sent and is retried next run. Dedup key = rule + source/target/path/service (DROP hits: device +
remote port); a persisting alert repeats at most every 6 hours. `--test-bark` sends a `[测试]` (test) connectivity push.
Tests: `tests/test_netsec_bark.py`.

## Data sources and blind spots

- Router: `/proc/net/nf_conntrack` metadata via a restricted key (fixed command, source-IP check, no forwarding /
  agent / X11 / PTY). No page content, domains, files or byte counts. LAN hairpin traffic is listed separately.
- IP/MAC are not identity. Same-LAN east-west traffic mostly bypasses the router, so this is not a whole-network IDS;
  short connections may expire, and hardware offload / IPv6 coverage is unverified.
- Journal reads are capped (SSH/kernel/fail2ban 4000/2000/1000 lines) and look back at most 1 hour; caps are reported.
- An unprivileged user cannot see root-only UFW rules or the fail2ban ban table; app logins (NAS, reverse proxy) are
  not covered. `NO_NEW_ALERT_IN_OBSERVED_SCOPE` is not a proof of safety.

## Retention and resources

Daily reports: at most 30 days, 10 MiB per day, 120 MiB total (oldest deleted first, so a full disk shortens
history). `cron.log` rotates at 2 MB keeping one `.previous`. Logs keep endpoints, counts, hashes and summaries only;
no page content, credentials, env vars or keys. Measured cost: ~4 s per run, ~26.5 MiB peak RSS.

## Disable

Remove only the `home-network-monitor` BEGIN/END block with `crontab -e`, leaving other jobs intact. Stopping the
monitor never changes the network.
