# LangGraph inventory of all flows (1): use a graph

> Main page `langgraph-flows.md`, other flows in `langgraph-inventory-2.md`, escalation in `langgraph-ladder.md`.
> After migrating one, change its verdict to "migrated".
> Criteria codes: ① branches on results ② fallback to another tier ③ retry / repair loop ④ waits for Alex's decision
> ⑤ resume from a breakpoint (cross-round state machine / claim→pushing / cursor).
> Method: `flowcheck.shape` scans all functions in src/ services/, 224 match the shape, merged by entry into flows and read
> one by one; step / branch counts are estimates from reading the code.

## Waves (suggested order)

- **W0 foundations** (others depend on them): sample graph → generic decision node → escalation-fallback subgraph → executor write graph.
- **W1 fix P0 / duplicate pushes along the way**, including the family-message entry chain.
- **W2 big monoliths.**
- **W3 the other M**; **W4** low-frequency S. Within a wave, order by number of open issues.

## Inventory

| Flow (path::entry) | Steps / branches | Criteria | Verdict | Size | Wave |
| --- | --- | --- | --- | --- | --- |
| `agents/high.py::run_high` | 3 / 4 | ①③ | migrated (`HighFlow`, `agents-high-graph.md`): sample, no checkpointer | S | W0 |
| `ownerdecide.py::owner_decide / handle_action` | 9 / 22 | ①④⑤ | migrated (generic decision node `decidegraph.py`, `decide-graph.md`) | M | W0 |
| program → model-tier self-heal (6 hand copies) | — | ②③④ | use a graph: collapse into one subgraph | M | W0 |
| `core/executor.py::Executor.execute` | 6 / 10 | ③⑤ | migrated (`core/writeflow.py`, `executor-writeflow.md`): backoff retry on read-back errors, running / unknown re-read later | M | W0 |
| `wifi_channel/watch.py::run_once` | 12 / 10 | ①⑤ | migrated (`WifiFlow`, `wifi-channel-flow.md`) | S | W1 |
| `feishu_bot/gapwatch.py::propose / progress` + `feishu_bot/gaps.py::handle_reply` | 10 / 16 | ②③④⑤ | migrated (`capability-gap-flow.md`) | M | W1 |
| `notifyfeishu.py::deliver` + `mcpgw/cli.py::_alert_send` | 10 / 30 | ②③ | migrated (`notify-flow.md`) | L | W1 |
| `klasso_watch/watch.py::run` | 25 / 85 | ①②③⑤ | migrated (`KlassoFlow`) | L | W1 |
| `gmail_watch/watch.py::run / handle_one / resolve_deferred` | 18 / 60 | ①③⑤ | migrated (`gmail_flow`) | L | W1 |
| `gmail_watch/caldiff.py::process / handle_action` | 16 / 33 | ①④⑤ | migrated (`gmail-caldiff-flow.md`) | M | W1 |
| `exs_watch/watch.py::run` | 8 / 10 | ①③⑤ | migrated (`ExsFlow`, `exs-watch-flow.md`) | S | W1 |
| `dev/dispatch.py::Dispatcher._drive / _leg_outcome / _heal` (single dispatch) | 25 / 60+ | ①–⑤ | migrated (`dispatch-flow.md`) | L | W2 |
| `feishu_bot/bot.py::_handle` | 40 / 150+ | ①–⑤ | migrated (`feishu-turn-flow.md`); open issues unchanged | L | W2 |
| `feishu_bot/confirmwrites.py::run` | 3 / 2 | ①⑤ | migrated: run the calendar after reading back the reply | S | — |
| `gateway/agent.py::handle` + `gateway/say.py::say` | 8 / 40 | ①②③ | migrated | M | W2 |
| `idle/publish.py::step` | 10 stages | ④⑤ | migrated (`Round`, `idle-publish-graph.md`): one PG thread per publish, waits for next round / Alex with interrupt, DB still the source of truth | M | W2 |
| `idle/sell.py::handle` · `idle/keepalive.py::tick` · `idle/buyers.py::tick` | 10 each / 15–30 | ②③④⑤ | migrated (`idle-*-graph.md`, approval subgraph `approvalflow`) | L | W2 |
| `deals_kb/live.py::answer_flow / run_job` | 10 / 12 | ①②⑤ | migrated (`AskFlow` + `JobFlow`, `deals-flow-graph.md`): task records are the source of truth, no checkpointer; replay matches the old version field by field | M | W2 |
| `feishu_bot/coordbot.py::_handle / confirm` | 6 / 23 | ③④⑤ | migrated | M | W3 |
| `feishu_bot/elsainv.py` + `sysbot.py::run_fix` | 9+6 / 28 | ①②④⑤ | migrated | M | W3 |
| `doctor/run.py::process` | 10 / 9 | ①③⑤ | migrated (`run.CaseFlow`, `doctor-graph.md`): the ticket is the source of truth, persisted out is the resume point, no checkpointer; read-back accepts only committed, dry run writes nothing | M | W3 |
| `feishu_bot/deepanswer.py::escalate` + `sysagent.py::investigate` | 5 each / 7–12 | ②③ | migrated | M | W3 |
| `home_network_monitor/triage.py::process` | 14 / 45 | ①②③⑤ | migrated | M | W3 |
| `connectors/school_day.py::sync` · `school_activity.py::sync` · `calendar_same.py::ensure` | 9 / 15–20 | ①②⑤ | migrated (`calendar-reconcile.md`) | M | W3 |
| `convo_cal/watch.py::process` | 10 / 25 | ①③⑤ | migrated (`convo-cal-flow.md`) | M | W3 |
| `school_watch/watch.py::run` | 9 / 12 | ①②⑤ | migrated (`school-watch-flow.md`) | M | W3 |
| `mycity/watch.py::run` | 10 / 25 | ①③⑤ | migrated | M | W3 |
| `tesla_charge.py::_tick` | 10 / 27 | ①②⑤ | use a graph: one thread per charge | M | W3 |
| `dev/swscan_global.py::run_global` | 11 / 25 | ②④⑤ | use a graph: earlier "linear" verdict was wrong, has rollback and major-version decisions | L | W3 |
| `connectors/hostupgrade.py::pkg_upgrade` | 10 / 25 | ①②④⑤ | use a graph (server side; rusty's brew_upgrade must stay stdlib, untouched) | L | W3 |
| check-in `autocheckin/alex_agent.py::run_agent` + gate | 8 / 12 | ②⑤ | use a graph: supervisor / reservation layer; flow DSL untouched | M | W3 |
| `deals_kb/buy.py::run_job / track_due` + `deals_kb/flow.py::chain_agent` | 9 / 10 | ①②⑤ | use a graph | M | W3 |
| `deals_kb/ingest.py::process` + `deals/mextract.py::process` | 5 / 6 states | ③⑤ | use a graph: a small graph per item | M | W3 |
| `deals_watch/watch.py::run_heat` + mail branch | 10+8 / 25 | ①③⑤ | use a graph | M | W3 |
| `connectors/musepopup.py::heal` + `connectors/musechat.py::_ready` | 6 / 10 | ②③ | use a graph: first use of the escalation subgraph | M | W3 |
| `dev/ask.py::ask` | 8 / 20 | ②③ | use a graph: escalation subgraph instance | M | W3 |
| `deals/jargon.py::resolve` | 5 / 6 | ③⑤ | use a graph | S | W4 |
| `dev/dispatchhost.py::move_to` | 9 / 8 | ①⑤ | use a graph: keep the pause in a checkpoint | S | W4 |

Each migration ticket's acceptance criteria list the node breakdown and the issues to fix along the way.
