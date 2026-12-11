# System bot as coordinator

Goal: talking to the "Gideon system" bot feels like talking to the main session — view/write the backlog, dispatch, pause, analyze causes.

## Flow
`bot._handle` (system branch) calls `coordbot.handle` first; **code** recognizes the intent, no chat model involved. Only unrecognized messages fall through to the existing "fix / do / chat" flow.

Phrases are Chinese (regex-matched), glossed.

| Alex says | Action | Capability |
| --- | --- | --- |
| 「看看排期」 (show backlog) | list open items grouped by priority, numbered; numbers saved in `coord.json` | `backlog.list` |
| 「1、2、3 去派吧」 / 「把 bl-x 派了」 (dispatch these) | map numbers to ids -> mark auto-dispatchable, append to queue, read back order.txt | `queue.add` |
| 「bl-x 插到 bl-y 后面」 / 「排到最前」 (reorder) | enqueue at a position and read the order back | `queue.insert_after` |
| 「先暂停自动派」 / 「恢复自动派」 (pause / resume) | drain switch, read back | `queue.pause` / `queue.resume` |
| 「派活状态」 / 「队列里有啥」 (status) | running / current item / queue / stuck | `dispatch.status` + `queue.status` |
| 「为啥 xxx」 (why, backlog-related) | produce a plan only, file nothing (below) | none (`coord.analyze`) |
| 「就这样派吧」 / 「写到排期」 / 「自动派」 (confirm) | file the item per plan (quote + root cause + evidence), enqueue at the planned position, read back | `backlog.add` + `queue.*` |
| plan amendments | regenerate the plan and ask again | — |
| 「算了」 (never mind) | discard the plan | — |

`backlog.show / note / reopen / drop` are also registered in the executor for chat tools and future entry points. reopen clears the park markers it invalidated (`dispatch-selfheal.md`).

## Analyze -> confirm -> file
1. "Why" -> `coord.analyze`: the prompt carries the full thread, notification evidence, an open-backlog summary, dispatch status, and **field evidence pre-read by code** (`field_evidence`: details / recent log / dispatch records / stuck records of the named item, or the dispatcher's current item if none named; the last 8 lines of `history.jsonl`, 25 of `tick.log`, 40 of `dispatch.log`). Only the last 64KB is read; each section is capped separately (logs keep the newest); unreadable sections are reported as such. Every line is redacted: JSON-style tokens, Cookie / Authorization / Set-Cookie values, bare Basic / Bearer credentials, `cookie=` / `pwd=` / `session=`, JWTs; continuation lines of an unfinished header are masked; when a value cannot be parsed the rest of the line is masked (fail closed); over-long lines keep head and tail. **Strong-model chain Codex -> Claude** (auto account switching; system content contains no family data; registered as `coord-analyze` in `config/agent_uses.toml`). Its read tier only sees the repo, so out-of-repo logs / backlog DB are injected by code; tools only read repo code; the reply is JSON.
2. `parse_plan` validates in code (conclusion, proposal title / acceptance, priority / queue-position enums), renders a plain-language "conclusion / what happened / what you need to do / proposed fix" and asks for confirmation. The plan is stored in `coord.json[thread]`.
3. Only an explicit confirmation (`CONFIRM_RE`) files and enqueues. ⛔ No confirmation, no item, no enqueue. Items from the same thread and plan carry the marker `协调方案 <thread>#n`; repeated confirmations do not refile.
4. If `ops.risky` matches public exposure / vehicle control / spending money / login-authorization keywords -> file only, do not enqueue, and ask Alex to authorize first (`backlog-run-authorized`).

## Retries and idempotency
Request ids for filing / enqueueing derive from "thread + plan hash + step" (not the message id), so replying "confirm" again after a partial run replays the same requests: succeeded steps return the previous result, unknown ones are not rerun, only missing steps are done; filing also dedups on the note marker `协调方案 <thread>#<plan hash>#n`. A new plan (different hash) in the same thread means new items. Writing order.txt takes a cross-process lock (`dispatch.order_lock()`, shared with `set_order` in the `dispatch order` CLI, so concurrent updates aren't lost); a read-back mismatch after enqueue is recorded as unknown (not "not done").

Verify for file / note / drop / reopen trusts only a read-back from the source of truth (`Backlog.read_back`: in DB mode, query by id directly; ⛔ no sync, no outbox overlay, no cache fallback). If the DB is down and the op went to the local outbox, the receipt is unknown; the next backlog command flushes it. It also checks that *this* op landed via its uid (`Backlog.op_landed`) and this run's log entry, so an older note cannot stand in. ⛔ Never use `get()` for read-back — offline it returns an optimistic "cache + outbox" view.

Hardening:
- Coordinator handlers check `ctx.actor == alex` themselves (the gateway exposes enabled capabilities to other registered users).
- Pause / resume / reorder only react to imperative sentences; questions (「吗」「是不是」「有没有」) only get status.
- Request ids are counted per **plan identity + step** (`coord.json` `tries`, key `<plan hash>#<step>`). The executor replays even failed receipts for the same id, so only a failed step (nothing done before the side effect) bumps the counter for a new id, and only on the **next different** confirmation message (`retry_due` records step -> message id; redelivery of the same message keeps the id; ⛔ no automatic retries on Alex's behalf). unknown / running keep the old id and only replay (⛔ no rerun). rejected / needs_clarification leave no receipt and do not bump. Counters start at 0. A failed plan amendment invalidates the old plan. The authorization check also looks at the quote / evidence in the note.

## Single source of truth for the queue
`dispatch.order_ids()` (order.txt) + the drain switch, replacing the hand-written `ops/q_runner.sh`; `coord.ops` is the only implementation and both capabilities and the bot call it.

## Reporting
Filed items are registered in `fixes.json` (key `<thread>#<item id>`, `coord: true`). `sysbot.progress()` (run by gapwatch) replies in the original thread with "item id + plain title + result / blocker"; when a batch finishes it says so. Failed sends retry next round; the key is persisted before sending.

## Alternatives considered
- (1) Off-the-shelf bot / ticketing (Jira, Linear bots): external accounts, and dual writes against the NAS backlog DB. (2) Let the model drive backlog tools (`agent.handle`): violates "writes are gated by code". (3) Custom intent regexes + existing Backlog / dispatch code: no new dependencies.
- Security: no new ports or secrets; every write goes through executor + request_id + read-back; only Alex's union_id is accepted. Decision: (3).

## Sources of truth
Backlog = the gideon DB on the NAS; queue = dispatch order.txt; plan state = `coord.json` (`shared` dir). Replay tests `services/feishu_bot/test_coordbot.py` and `tests/test_coord.py` run with the full suite.

## Facts that change
Numbers are only a snapshot: `coord.json` stores **the id list from the last listing**; if the backlog changed, list it again. Queue order and pause state are read fresh every time, never cached.

## Agent fallback
Only the "why" analysis uses a model (two strong tiers); if both fail, reply honestly that analysis failed — no invention, no filing. Intent recognition, filing, enqueueing and reporting are all code.

## Change and failure handling
Phrasings the regexes don't cover fall back to the original chat flow (the queue is never touched by mistake); to add a phrasing, edit the regexes in `coordbot.py` and add a replay case. If any filing / enqueue step fails: that step reports failure, the rest proceed, and the plan is kept so "confirm" can retry; a read-back mismatch after enqueue -> error, ⛔ side effects are not rerun.
