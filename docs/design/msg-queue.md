# Unified inbound message queue

> A slow question must not block others. Conversation requests are normalized by each entry adapter into one envelope →
> PG queue on the NAS → claimed by lane key (serial within a thread, parallel across threads / people) → handled →
> answered on the original channel by the exit adapter. Code `src/gideon/msgq/`; Feishu adapter
> `services/feishu_bot/queued.py`; config `config/msgq.toml`; migration `backlog_sql/0035_msg_queue.sql`.

## Stages

**Off by default** (`bots = []`): the third review round still has high-severity items open (a timed-out round can still
send / write, start-up ordering, credential masking); enable once fixed.
① Feishu Elsa `bots = ["elsa"]`. ② System bot: add `system` after ① is verified. ③ MCP chat interface: the chat tool
itself doesn't exist yet; wiring in "Entry adapters"; read-only quick-lookup MCP tools ⛔ never enter the queue.
Not listed in `bots`, migration / driver missing, or DB unreachable without the queue table ever confirmed → the old
single-threaded path (⚠ in the log). Rollback = push `bots = []`; unfinished rows stay.

## Envelope (`envelope.Envelope`)

Fields: see the code. The important ones: `channel` consumer group (`feishu:elsa`…, each entry claims only its own),
`source_msg_id` dedup key, `lane` conversation key, `sender` batching unit (group thread = thread|person), `priority`
(0 confirm / cancel, 1 normal, 2 background), `solo` never batched and a barrier in its thread.

## Three kinds of threads (`pool.Pool`)

- **Receive callback thread**: only writes the envelope to local `<state dir>/feishu/msgq/<bot>/` (0700 / 0600, fsync)
  and memory, ⛔ no DB (Feishu wants a reply within 3 s; a stuck DB ⛔ must not stall receiving).
- **Scheduler thread** (one): delivers local records into the DB in order, claims, renews leases, reclaims.
- **Worker threads**: handle and wrap up.
- "Busy? voided by a newer message? may it commit?" is all decided in memory (same meaning as `burst.Burst` in the
  single-threaded version); card claiming is under the same lock. At start, unfinished DB rows and local records are
  loaded into memory; until then everything counts as busy (cards answer "tap again in a few seconds"). One `channel` is
  consumed by one process only.

## Queue semantics (`gideon.msg_queue`)

- **Dedup**: `(channel, source_msg_id)` unique. Once handled the body is deleted and only the key kept; the row is
  deleted after `keep_done_days`.
- **Lane mutual exclusion**: transaction advisory lock on (channel, lane) + rows taken with `FOR UPDATE SKIP LOCKED` +
  a partial unique index as backstop.
- **Batching**: a new message pushes back everything pending in its thread by `quiet_s`; when due, consecutive messages
  from the same speaker at the head form one batch.
- **Void and redo**: another message in the thread while handling → the running batch's `cancelled()` turns true; at
  wrap-up it is put back to batch with the new one, not counted as a retry (nor are errors raised meanwhile). Messages
  after `seal()` can't void it; committing a preview also checks whether the same person spoke in the DM since and
  whether the preview's thread is busy.
- **Confirm / cancel words** (solo): what was pending is finalized and claimable at once; the running batch is sealed;
  they are never batched.
- **Priority**: urgent lanes first; one extra thread takes only urgent work, so "做" (do it) doesn't wait when all
  normal threads are busy. Card button claiming still happens in the callback; execution queues as an in-memory urgent
  item in the same lane, crash recovery relies on the existing `executing.json`.
- **Lease and reclaim**: a claim carries a `lease_s` lease renewed every 1/3; process gone or lease expired → put back,
  after `max_attempts` marked `dead` and the sender told. A batch (or button task) running past `hard_timeout_s`:
  the turn lock is taken back and the lane released, it ⛔ can no longer send or use write capabilities, and the batch
  counts as one failure.
- **⛔ No double replies, ⛔ no direct execution of old words**: each reply is recorded in `sends` before sending (locally
  when the DB is down); if already sent on reclaim → only "刚才中断了" (I was interrupted); if a reply went out and the
  handler didn't honour the void, later messages form a new batch; batches received before a restart or reclaimed carry
  `replayed`, so a consignment "发吧" (publish it) must be confirmed again; anything older than `stale_s` and never done
  is dropped and the sender told.
- **DB outage**: messages accumulate locally and are delivered in order afterwards; if not delivered within 30 s each
  thread gets one "记录库暂时连不上" (record DB unreachable). Unrecorded completions are recorded later the same way. Bad
  records that can't be inserted are renamed `.bad` and alerted.
- **Credentials**: recognised passwords / tokens are stored only masked in the DB; the original stays local in `keep/`.
- **Rate limit / alerts**: more than `rate_per_min` per person per minute → the rest are delayed (not dropped); one
  person occupies at most `max(2, workers-1)` threads; backlog, stuck, abandoned, expired → DM `msgq.backlog`, at most
  once an hour per kind.
- **Wake-up**: the process wakes its scheduler directly, other processes via `NOTIFY gideon_msgq`, a timed round as backstop.
- **Memory guard**: with available memory below `min_free_mb` only urgent work is taken.

## Handling graph

The graph is in `msgq/flow.py`; the resume point is the queue row, no checkpoint.

<!-- flowgraph:msg-batch -->
```mermaid
graph TD
    START --> check
    check -.->|fresh| handle
    check -.->|interrupted| note
    finish --> END
    give_up --> END
    handle -.->|error| retry
    handle -.->|ok| finish
    note --> finish
    retry -.->|again| END
    retry -.->|dead| give_up
```

## Safety under parallelism (the Feishu bot used to rely on one thread)

- **Turn lock** `core/turnlock.py`: a worker holds it for the whole job, yielding only in `LocalLLM.chat`,
  `runner.run_agent` and read-only tool fetches. Those are the really slow parts; all other state handling still runs in
  one thread at a time.
- **Write capabilities** don't yield while holding the capability lock (`turnlock.pinned`, ⛔ two threads waiting on each
  other); consignment goes one item at a time, and only the inbox items that were looked at are cleared.
- Merges replace a whole "record" (⛔ never splice two versions of a confirmation card with `ts` / `pid`).
- **State files** `core/statefile.py`: other threads change `pending.json` etc. while yielded; `load` remembers the
  original, `save` does a three-way merge and writes only its own changes.
- **Executor**: one per worker (SQLite connections are thread-bound); crashed receipts are collected once at start.
- Still mutually waiting: slow work other than models (sending to Feishu, consignment on the phone, write read-back).
  Before loosening, prove that section touches no shared state.
- A timed-out stuck thread can't be reclaimed; it occupies a slot until restart.

## Entry adapters (pluggable)

An adapter does three things: event → `Envelope` then `Pool.enqueue`; `Handlers.handle(batch)` restores the event from
`payload` and hands it on; replies go out its own exit (call `pool.sent(batch)` first; raising `Abandoned` = ⛔ don't
send). MCP chat interface (stage ③): `enqueue` to `channel="mcp"` → wait for the row's `state/result` with a timeout →
on timeout return the row id for later lookup; the result column gets widened then (now only a label, ≤200 chars).
When another process inserts directly, the consumer's `busy` must see it first; that comes with ③.

## Off-the-shelf evaluation

| Candidate (maintenance / license) | Why not |
| --- | --- |
| Kafka (active, Apache-2.0) | Resident JVM, ports and accounts; a few hundred messages a day, heavy ops on a small server for no gain; claiming and business state not in one transaction |
| RabbitMQ (active, MPL-2.0) | One more service and account set to back up and upgrade; state reconciliation is ours anyway |
| Redis Streams (active, Redis 8 tri-license) | No per-key serialization; mutual exclusion and dedup still self-written; no cross-store transaction |
| pgmq (active, PostgreSQL) | Needs an extension the DSM PostgreSQL package can't install |
| Procrastinate / PGQueuer (active, MIT) | Per-key serialization and retries, but no quiet batching, void-and-redo, confirm-word barrier or commit sealing; a fork of the fetch SQL is bigger than writing it |

(Maintenance and licences from existing knowledge, not checked online; security: no new open port.)
Conclusion: build it. One table + the existing
`psycopg`, no new dependency or port; same DB as backlog, dispatch state and LangGraph checkpoints, claim and wrap-up in
one transaction.

## Source of truth and periodic checks

Queue = `gideon.msg_queue`; parameters = `config/msgq.toml`. Backlog check:
`SELECT state, count(*) FROM gideon.msg_queue GROUP BY state;`; the reason for `dead` rows is in `result`.

## How changing facts are derived

Backlog / oldest wait are queried every 5 s; whether a claimer is alive is judged by pid on the same host, otherwise wait
for the lease to expire.

## Agent fallback

The queue is all code criteria, no model; the model chain and degradation for handling stay in `bot`. Repeated handling
failure → `dead`, tell the sender, DM an alert.

## What will change / failure handling

- New entry: write an adapter + new `channel`; table and pool unchanged. Schema change: new migration, ⛔ don't edit 0035.
- Problems: `msgq:` lines in `pm2 logs feishu-bot`.
