# The flow graph of one klasso-watch round (KlassoFlow)

> Main page `klasso-watch.md`; API / jitter / notification rules in `klasso-watch-api.md`, `klasso-watch-jitter.md`,
> `klasso-watch-notifications.md`; pushing through the family message entry graph: `msg-entry-klasso.md`. Code
> `services/klasso_watch/klasso_flow.py` (graph) + `watch.py` (rule functions, thin `run` shell).

## Why a graph

`watch.run` used to be the repo's largest monolith (~700 lines of closures: page fallback, fetch retries, per-unit push,
stale-ok alert), and each new fallback meant another branch inside it. As a graph: one small method per step (≤150 lines), a
named route per branch, structure on this page, tested per edge. Rule functions (parsing / dedup / rendering) stay in
`watch.py`; the graph reaches them via `watch._Here()` (a view of module attributes), so monkeypatching `W.xxx` still works.

<!-- flowgraph:klasso-watch -->
```mermaid
graph TD
    START --> load
    baseline --> END
    compose -.->|push| links
    compose -.->|useless| skip_unit
    conv_health -.-> baseline
    conv_health -.->|round| notifs
    convs --> conv_health
    dedup --> split_units
    feed_api --> feed_switch
    feed_migrate --> convs
    feed_page --> feed_switch
    feed_switch -.->|migrating| feed_migrate
    feed_switch -.->|steady| convs
    fetch -.->|api| feed_api
    fetch -.->|failed| fetch_failed
    fetch -.->|page| feed_page
    fetch_failed --> END
    fingerprint -.->|block| img_lost
    fingerprint -.->|go| summarize
    fingerprint -.->|known| skip_unit
    finish -.->|advanced| END
    finish -.->|stuck| stale_check
    generic --> links
    img_lost --> next_unit
    links --> push
    load --> fetch
    next_unit -.->|done| finish
    next_unit -.->|more| fingerprint
    next_unit -.->|videos| video_next
    notifs -.->|idle| finish
    notifs -.->|work| dedup
    push -.->|failed| unit_failed
    push -.->|sent| record
    record --> next_unit
    skip_unit --> next_unit
    split_units --> next_unit
    stale_check -.->|quiet| END
    stale_check -.->|send| stale_send
    stale_send --> END
    summarize -.-> compose
    summarize -.-> generic
    summarize -.->|retry| unit_failed
    unit_failed --> next_unit
    video_check -.->|compress| video_compress
    video_check -.->|ready| video_send
    video_compress -.->|fallback| video_fallback
    video_compress -.->|ready| video_send
    video_download -.->|check| video_check
    video_download -.->|download_failed| video_fallback
    video_fallback --> video_record
    video_next -.->|done| fingerprint
    video_next -.->|download| video_download
    video_next -.->|read| video_read
    video_read --> video_record
    video_record -.->|retry| unit_failed
    video_record -.->|verified| video_next
    video_send -.->|fallback| video_fallback
    video_send -.->|record| video_record
```

## Nodes

| Stage | Nodes | What they do |
| --- | --- | --- |
| Fetch | `fetch` → `feed_api` / `feed_page` / `fetch_failed` | 3 retries; post API if readable, else the web page (alert only after 2 rounds); alerts on expired login / repeated failure |
| Source switch | `feed_switch` → `feed_migrate` | in the page ↔ API switch window, old posts already pushed by the other source (matched by timestamp) are recorded, not pushed |
| Dedup and grouping | `convs` → `conv_health` | conversation API by message id (`conv_api`), else page content blocks + dated identity (`conv_web`); alert on repeated API failure; feeds the school cache |
| Baseline | `baseline` | first run records without pushing |
| Notifications | `notifs` | a notification is a pointer: follow to the post and push only additions; wait if comments were not read |
| Dedup / units | `dedup` → `split_units` | same text in several conversations pushes once; what the Gmail fallback pushed is not repeated; one unit per message / post, notifications merged into one |
| Per unit | `next_unit` → `fingerprint` | download new images, dedup by content fingerprint; **self-check gate** block (images expected but 0: alert, no push) / known (all images already pushed) / go |
| Summary | `summarize` → `compose` / `generic` / `unit_failed` | PDF text, image transcription, face recognition, model summary; text only and no model = no push, retry next round |
| Links | `links` | links are extracted from the original by code (below), ⛔ not by the model |
| Push / record | `push` → `record` / `unit_failed` | push via the family entry graph; only success records seen / fingerprint / ledger snippets, persisted per unit |
| Close | `finish` → `stale_check` → `stale_send` | ok_ts advances only when the whole round pushed; stuck for 3 hours tells Alex once ("sending" recorded before pushing) |

## Checkpoints and side effects

Video attachments go through `video_next` before the image fingerprint; readback and replay: [video attachments](klasso-watch-video.md).

One cron run = one graph run, ⛔ no checkpoints: cross-round state is only `seen.json` (persisted after each unit pushed /
handled); push idempotency comes from the entry graph ledger + executor request_id. The stuck alert goes claim → pushing →
result: record "sending" first (title / text / request_id), then done / failed; an executor `running` (replayed receipt of a
crash midway) = stays "sending", asked again with the same id next round, ⛔ no new id. Family-day calendar writes only happen
in `compose` / `generic`, pushes only in `push`. The external source (Klasso) is still read by this path only; matching with the
Gmail notification mail: `msg-entry-klasso.md`.

## Links extracted by code (`links`)

After `compose` / `generic`, before `push`: code extracts addresses from the original (messages / comments / PDF text) and lists
them in a final "链接" (links) line, replacing or removing ones the model miscopied. See `klasso-watch-links.md`.

## Related fixes and regression locks

- Before a click the conversation in the URL is recorded and list items are identified by preview; clicking another item with
  the URL unchanged counts as not opened (`watch.same_conv`).
- New responses are recognised by request send time (`requestWillBeSent` wallTime, `cdp.Page.req_at`) after the click, ⛔ not
  by counting bodies at fetch time.
- Gmail fallback records carry the mail time `mt`, checked against each message's createDate (`ledger.MSG_NEAR_S`); the same
  sentence resent the next day is still pushed.
- Replying to a teacher with the same text in the same conversation clicks Send once per 24h (`klasso-reply-marker.md`).
- Locks: `test_flow.py` (graph / stuck alert / mail time), `test_fetch_wait.py` (click / response), `tests/test_klasso_reply.py`.

## Existing options evaluated

(1) LangGraph; (2) keep hand-written closures; (3) Temporal / Prefect. LangGraph is MIT, local, no port or credentials
(tracing forced off); (3) needs resident services. Conclusion: LangGraph via `adapters/flowgraph.py`
(`langgraph-flows.md`), no second state machine.

## Truth, derivation, fallback

- Flow structure = `KlassoFlow.build`; this mermaid is checked by `test_flow.py::test_flowchart_in_design_doc`, every edge by
  `test_every_conditional_edge_walked`. Rules and limits stay in `watch.py` (`MAX_UNITS` / `OK_STALE_S` / `FAIL_ALERT_AFTER`…).
- `MSG_NEAR_S` (6 hours) is a wide margin between "the mail arrives within minutes" and "a next-day resend is ~24 hours later";
  source in `msgentry/ledger.py`.
- Summaries go through the runner (Qwen → Codex → agy → Claude); all unavailable → `summarize` retries (text only) or generic
  (with images), never pushing the raw original.

## What may change / what to do on errors

- New step / fallback: a node + named edge + one walk in `test_flow.py`, update the mermaid; ⛔ no branches stuffed into a node.
- Odd round: match watch.log lines to nodes; replay `GR.trace` to see which edges ran.
