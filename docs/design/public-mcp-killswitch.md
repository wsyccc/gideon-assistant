# Public MCP entry: Lark one-tap kill + daily public probe + netsec baseline

Overview `public-mcp.md`. Code `mcpgw/killswitch.py`, `mcpgw/daily.py`. Tests `tests/test_mcpgw_killswitch.py`, `services/feishu_bot/test_mcpgw_button.py`, `services/home_network_monitor/test_monitor.py`.

## One-tap kill

Status: `mcpgw.kill` enabled (verified on the server; evidence in the capability registry `verified`).

Flow: the system bot DMs Alex a card with one "kill public entry" button (value `{"mcpgw":"kill"}`) -> `bot.handle_card_action` accepts only Alex -> executor write capability `mcpgw.kill` (server) -> readback = a fresh State re-reads the flag + the local gateway answers 403 on `/mcp` right now. Connection refused = not listening, counts as closed; timeout / reset -> unknown, never closed. Readback bypasses `http_proxy`.

- **Callback**: within 3 s only a toast (no card swap that could overwrite a result card). The work is `job.urgent`: own thread + fresh executor, never the single-thread chat pool.
- **In-flight record**: before replying, one atomic write records "in progress" + dedups event_id (`<feishu state dir>/system/mcpgw_kill_state.json`, 600); removed once the result card is patched. If unwritable, the kill runs synchronously before replying.
- **Resume ordering**: clicks and recovery carry `if_not_resumed_since = click time in ns` (Feishu event create_time preferred, taken once). create_time has ms resolution, so it maps to the **last ns of that ms** (`click_ns`): a resume in the same ms always counts as before the click and the click still closes. Closing is the safe direction. Comparison is strict (`>`), so an emergency kill at the same instant is never rejected; an unreadable RESUMED marker counts as never resumed.
- **Recovery**: if the process dies after replying, the listener re-closes on startup (background thread) with a new request_id and the click time. `State.set_kill` decides "resumed after the click?" atomically under `kill.lock` (resume records the `mcpgw/RESUMED` ns time, then deletes the flag, under the same lock). Resumed -> do not close, card says "superseded by resume"; otherwise close and read back.
- **Card ordering**: with several clicks on one card, only a later click's result overwrites. Order = (click ms, non-success?, local receive seq). The click ms is min(Feishu create_time, local). Within one ms the true order is unknown, so a not-closed / unknown result beats success (better Alex clicks again than a false "closed"); same-kind ties use receive order. `_CARD_TS` + `card_ts` in the state file survive restarts; patching runs under `_CARD_LOCK`.
- kill / resume are serialized across processes via `mcpgw/kill.lock`; state temp files use random suffixes so concurrent threads do not clash. Each click gets a new request_id (reuse would make "close -> resume -> click again" a replay).
- **No resume on the card**: reopening only via `resume` on the server (probe first).
- Cards appear: one per gateway alert (the card is the alert body); one per failed daily probe; `bin/gideon-mcp killcard --real` manually. `mcpgw.` is in `FORBIDDEN_CAPS`, unreachable by public clients.

## netsec baseline

The scanner's `config.json` `expected_listeners` registers `tcp 10.0.1.6:18765`; 18765 is added to the inbound port table (see `services/home_network_monitor/README.md`).

## Daily public probe

cron `mcp-probe` (server 09:23) runs `bin/gideon-mcp probe-daily` (`mcpgw/daily.py`) with the probe credential, so it raises no cards (`--as-stranger` behaves like an outsider; see the threats page). With `[probe] public_live = false` it only records skipped (no pre-launch false alarms). Once live, it picks the checklist by the current kill flag (closed => all 403) and probes `public_base`; `status=0` gets a bounded re-probe. Any failure -> `netsec.risk` push to Alex (body includes the fallback `bin/gideon-mcp kill`) + a kill card, neither blocking the other; results in `probe-daily.json` + audit `probe_daily`. rc: 0 if the push succeeded, else 1 (caught by service-health). Limit: the server reaches NPM via router hairpin on the public IP - same NPM rule as external clients, but WAN / ISP-side problems are invisible.

## Off-the-shelf options

| Candidate | Maintenance / license | Security and fit |
| --- | --- | --- |
| Feishu long connection `card.action.trigger` (lark-oapi, already used, `feishu-card-confirm.md`) | Official, MIT | Outbound only, no new public surface; Feishu supplies the button identity (union_id) |
| Feishu HTTP card callback | Official | Needs another public callback endpoint, larger attack surface |
| Third-party uptime monitor (UptimeRobot etc.) | Commercial SaaS, closed | Hands the entry to an external account; status codes only, no traversal / SSRF checks |
| Reuse `mcpgw/probe.py` + cron + service-health | Self-maintained | Same checklist as the launch review, no new dependency |

Decision: existing Feishu long-connection callback + existing probe checklist and cron. Rationale: no new public surface or dependency, one shared checklist. No pending confirmation - closing must be one tap.

## Source of truth

- Kill flag = server `~/.local/state/gideon/mcpgw/KILL`; the card is only an entry point. If Feishu changes the card / callback spec (e.g. button error 230099), re-read its docs and update `killswitch._card`.
- Closed? = flag present now + gateway answers 403 now (always read live; never trust an old card result).
- Live? = `config/mcp_gateway.toml [probe] public_live`; changed by the main session.

## Agent fallback

No model call anywhere in the chain: who may click, what runs and the readback rules are all code. The fallback is a human (Alex's phone button / ssh kill / disabling the host in NPM).

## Failure handling

- Button does nothing: the system app is not subscribed to `card.action.trigger` (long connection) in the Lark console -> fall back to `ssh server … bin/gideon-mcp kill`, then fix the subscription.
- Card shows unknown: click again (idempotent), or read `killed` via `bin/gideon-mcp status` on the server.
- Daily probe false alarm: run `bin/gideon-mcp probe https://gideon.home.example` to see which item; usually an edited NPM rule or an expired certificate.

## Alerts (gateway Alerter)

One event = **one** kill card for Alex (the card is the body, no separate push). The body is three plain-language parts written by code (command ids only in "details"), no model; every alert passes `plainout.problem(family=True)` in tests. Request threads only enqueue (synchronous sending once stalled `/oauth/register` ~40 s); a background thread sends (queue 100; overflow dropped, no cooldown recorded).

Delivery ledger (`server.Alerter` + `cli._alert_send`): on enqueue, write with a fixed rid to `mcpgw/alerts_pending.json` (600); delete only once sent. Failures retry in-process at 60 s / 300 s; on restart, first take the journal's exclusive lock, `replay` takes over (unreadable journal moved to `.bad-*`), then open the port; 3 attempts total. Card uuid = rid (Feishu dedup window 1 h): record `card_at` before sending; a reply without message_id is unknown; afterwards only the card is retried, never push, and nothing is sent after 50 min (rather miss than duplicate). Fallback push only when the card could never have been sent: pre-send failure (Feishu unusable) -> `mcpgw.alert.bark`, Bark only; explicit Feishu rejection (`LARK_DEFINITE_CODES`; other codes are unknown) -> `mcpgw.alert` Feishu text (Bark only if no Feishu message went out). Record via=push + category before pushing; request_id = rid + sequence, changed only on a definite executor failure; sent with force (the same text after cooldown is a new event, not swallowed by the 24 h body dedup). If bookkeeping cannot be written, stop (memory does not count it either). `serve` on SIGINT / SIGTERM stops accepting, waits for in-flight connections and the queue (<= 25 s, `kill_timeout` 30 s); unsent alerts stay in the ledger.
