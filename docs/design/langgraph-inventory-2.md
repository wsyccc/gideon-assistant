# LangGraph flow inventory (2): no / maybe / old list re-rated

> Continues `langgraph-inventory.md` (the use-a-graph page). Snapshot; criterion codes as on page one.

## Old "⛔ don't use" re-rated

| Old entry | New | Reason · where |
| --- | --- | --- |
| `core/executor.py` | **graph** | backoff retry on read-back errors, later read-back of running / unknown = ③⑤ |
| `connectors/**` | **split** | single call + read-back still no; `school_day`, `hostupgrade`, `musepopup` are multi-step state machines → graph |
| `node/**` | no | one-shot remote scripts; rusty's `brew_upgrade.py` runs on system python3.9, stdlib only |
| `ownerdecide.py` | **graph** | sending→pending→claimed→done/unknown + reclaim is a hand-written interrupt |
| `feishu_bot/gaps.py` | **graph** | new→proposed→scheduled→done across processes + waiting for Alex |
| `connectors/school_day.py` reconcile | **graph** | segment-by-segment writes, failed / unknown halfway, undo needs two days of observation |
| `dev/swscan*.py`, `hostupgrade.py` | **split** | `swscan_global` has rollback + major-version decision + cross-round hold → graph; `hostupgrade` → separate item; `swscan_fleet` / `swscan_handoff` per-host loop + dedup, no |
| `android_checkin/` check-in | **split** | the flow DSL is a linear interpreter, keep; the outer supervisor (tiers + live check + schedule phase2) → graph |
| Gates and validators | no | pure functions, criteria readable at a glance (unchanged) |
| CLI, rendering, timer shells | no | unchanged |

## No (still no after rescan)

| Flow | Reason |
| --- | --- |
| `agents/runner.py::run_agent`, `QwenBackend._run_consult`, codex / claude / agy `run`, `codexbin.heal / probe`, `consult.Session.handle`, `mistakebook`, `modeltiers` | single-tier primitives called by escalation subgraph nodes; rotation belongs to the pool (`langgraph-ladder.md`) |
| `dev/relay.py::Relay.step / resume` | event loop polling session files per tick, state is a few counters; underlies the dispatch graph's watch node (decided not to migrate) |
| `dev/review.py::run` | one review + save; rounds driven by dispatch heal |
| `dev/selfheal.py::decide` | pure classification; becomes the heal route function in the dispatch graph |
| `dev/deploy.py` reload / restart_when_idle | a single wait-until-idle loop |
| `dev/` intake, diskclean, onboard, donelanded, knowledge, codexdev, devengine; `dispatch.tick / _run_locked` | single call / pure criteria / queue loop |
| `voice/` (synthesize → check, install / remove engines) | linear, any failure returns code; switching / recordings / Xiaoxiao fallback are in the upper graph `voice-speak`; daily upgrade check is graph `voice-upgrade` |
| Gates: `*gate*.py`, bashwrite, shellgate, hooks, commitgate, pushgate, agyhooks, `deals/gate.py`, buyplan, portals, extract | pure criteria |
| `connectors/calendar_write.py::update_event` | validation + 1–2 PUTs; read-back of the two-part "following" write belongs to the executor item |
| musechat `_converse / _await_reply`, museapprove, musephoto | one side effect, polling is just read-back; unknown goes to the executor |
| school_search, course_find, school_cache, gmail.read_thread, chargepoint, connectors/deals, portalread, deals/kb, deals/methods | single read / write + read-back |
| `school_family_day.apply`, `swscan_fleet`, `swscan_handoff`, `deals/nodepage.run`, `klasso_watch/cdp.sweep`, ai_usage_exporter, `sessions/distill / archive` | per-item loop |
| `inbox/sync.py` + `sources/gmail.poll` | one loop per source, linear watermark cursor, early exit on error |
| `feishu_bot/listener.py::run_bot` | long-connection batching and dispatch; the flow is in graph `feishu-turn` |
| `mycity/login.py`, `exs_portal/session.py` | server-driven login callbacks / thin wrappers |
| `home_network_monitor/bark_notify.py::dispatch` | not migrated after measuring: importing langgraph takes ~4.5s on server, monitor starts a new process every 5 minutes (7–9s per round); linear merge + delivery, nothing to resume |
| `home_network_monitor/monitor.py`, router_monitor, evidence; `convo_cal/core.py`, `deals_watch/topic.py`, `caldiff.diff_calendar` | pure rules / functions |
| `photo_backup` run_once, `calendar_tz_audit` run | 4 linear steps, escalation inside runner |
| `mcpgw/server.py` authorization, killswitch; face/feedback, replyto, coord/*, invest/extract; `deals/live.start` | gate / single write read-back / single model / entry to the run_job graph |
| All CLIs (`dev/cli.py`, `cli.py`, `idle/cli.py`, `mcpgw/cli.main`, kbctl, methodctl), render, config.validate | thin shells |

## Maybe (evaluate on big changes, no item)

| Flow | Reason |
| --- | --- |
| `telegram_hezu` hezu2 multi-turn chat | multi-turn + hand-off to a person suits checkpoints; rare, no open items, no feature card |
| `agents/poolpick.py` ask_owner_for_order | waits for Alex's pool order (④); merge into the generic decision node, no separate migration |

## Bug patterns a graph fixes along the way

1. A degrade / fallback branch exits early or bypasses later gates → all fallback edges converge on one exit gate / closing node.
2. Wrong order of side effect and bookkeeping, pending persisted after the side effect → one side effect per node, claim first.
3. request_id recomputed across rounds, retry with the same id after failure, replay reading running → request_id in state, read-back node splits three ways.
4. Each place its own confirm logic, old card still valid after a new version → generic decision node + object version.
5. Duplicate pushes across sources → join the entry graph, the lookup node claims atomically.
6. Hand-copied escalation chains, blind escalation after acting → escalation subgraph stops on `unknown`.
7. Flow state in instance fields / marker files, lost on a new process or overwriting a human decision → checkpoints.
