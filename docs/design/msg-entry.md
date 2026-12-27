# One entry for family messages: shared processing ledger + entry graph

> Code `src/gideon/msgentry/` (`ledger.py` ledger, `flow.py` entry graph), card `msg-entry`; first use of `code.langgraph-for-flows`.

## Why

One mail could be handled by three watchers and give three messages: convo-cal edits the calendar and pushes; gmail-watch
pushes a summary; caldiff sees the edited calendar and asks about it. A Klasso message could likewise be pushed again by the
Gmail fallback (`msg-entry-klasso.md`).

## Flow

<!-- flowgraph:msg-entry -->
```mermaid
graph TD
    START --> lookup
    caldiff --> compose
    claim -.->|busy| skip_busy
    claim -.->|go| convo
    claim -.->|taken| skip_claimed
    compose -.->|say| push
    compose -.->|silent| record
    convo -.->|ok| prepare
    convo -.->|retry| stop
    lookup -.->|dup| skip_dup
    lookup -.->|new| claim
    prepare --> caldiff
    push -.->|fail| stop
    push -.->|ok| record
    record --> END
    skip_busy --> END
    skip_claimed --> END
    skip_dup --> END
    stop --> END
```

- **lookup**: groups by key into one item. All new keys already said by **the same source** → dup (with the previous title and
  date; gmail treats it as "crashed before recording its own state": resends the DM (same request_id, executor replay) and the
  confirm card, ⛔ no skip). Said by **another source** (the scheduled round announced the calendar first after waiting too long)
  → elsewhere: the conversation-calendar branch is not rerun, the summary is still pushed, schedule entries of "you need to do"
  for those days are removed, with a note that the calendar was already reported. A stored branch result / composed message
  from an unpushed earlier attempt is reused.
- **claim**: before pushing, `item["claims"]` is claimed atomically in the NAS PG (`msg-entry-claim.md`); all pushed by others →
  no push; someone still pushing → busy (skip this round, look at the outcome next round).
- **convo**: conversation-calendar branch (`convo_cal.watch.mail_branch`): locks the convo-cal state, reads the whole thread,
  judges / writes the calendar (executor + request_id + readback as usual) and returns "changed / to ask / waiting / days really
  handled" (past / not ours / withdrawn unwritten do not count); until delivery, convo-cal owns notification
  (`convo-cal-flow.md`). Not finished → retry (after 3 in a row stop waiting, push the summary).
- **prepare**: the source completes the summary from the branch result (Gmail auto-created events for teacher mails are not
  created on days the branch handled).
- **caldiff**: schedule comparison with Gideon's own calendar edits from the ledger (in the calendar summary given to the
  model) + days the conversation calendar handled: code drops changes on those days matching this contact's keywords, and
  questions whose days are **all** among them. If the scheduled round announced this mail while the branch waited for the lock
  → elsewhere. The confirm card is still sent separately (only for changes the conversation calendar did not cover).
- **compose**: one message per event. Summary first, minus "you need to do" schedule entries (class / leave / time …) on days
  already handled (a same-day form to hand in stays); the conversation-calendar part follows; a calendar change adds "· 已改日历"
  (calendar updated) to the title.
- **push / record**: record the composed message before pushing (⛔ the scheduled round must not use an old draft); only a
  successful push is recorded (convo-said with dates / summary pushed / convo-quiet / seen); push failed → stop, resent as is
  next round (⛔ not recomposed). Stored data is separated by source (`convo@gmail-watch`); the scheduled round records only keys
  nobody recorded and clears only its own. The item number is re-derived from keys at each step (a branch may merge items).

Four callers:
1. **gmail-watch, every mail to push** (`gmail-watch-flow.md`): mails from registered teachers (`[[contact]]` in
   `convo_cal.toml`) get the conversation-calendar branch + prepare; the Klasso fallback carries a claim key.
2. **convo-cal scheduled round** (Alex's own replies, Klasso conversations) → enters with a finished result (`always`, no dup),
   composed into the outbox.
3. **klasso-watch, each push unit** (conversations get the branch) → `entry_push`, `msg-entry-klasso.md`.
4. **exs-watch, each new announcement** (identical Klasso full text pushes once) → `exs-watch-flow.md`. A teacher mail Gmail has
   not yet seen and younger than `GMAIL_WAIT_MIN` (45 min) → not judged this round, wait for Gmail; if Gmail stops, judged anyway.

## Processing ledger (`ledger.py`)

`~/.local/state/gideon/msgentry/ledger.json`, cross-process flock, entries older than 60 days dropped.
- Keys: `gmail.msg:<Message-ID>`, `gmail.thread:<X-GM-THRID>`, `klasso.conv:<id>`, `klasso.msg:<id>`, `klasso.item:<push item>`,
  `exs.item:<id>`; any key seen = the same item.
- Text snippets: each pushed message normalised (NFKC, lowercase, only letters and digits, Chinese kept), **the whole** of it (up
  to `BODY_CAP`); the other path does a substring match on its original. klasso-watch records `by=klasso`, ref = conversation
  id, only when the content was pushed in full (Gmail splits mail into messages and every segment must match whole; post items
  match by push-item key). The Gmail fallback records the full text `by=gmail-fallback`, ref = conversation id in the mail, only
  when **delivered** (unknown does not count); Klasso items with images are not considered covered. Both accept only records
  within `NEAR_S` (36 hours) (⛔ quoted old messages / the same reminder next day).
- convo-cal writes one entry: note first, then own_cal (a failed record is only logged); the scheduled round's notice is
  persisted to the outbox first, and the entry graph records convo-said.
- dry-run uses read-only `snapshot_ledger()`; 0600, bad entries dropped. Stored drafts are named by source + request_id;
  records carry days / keywords; the scheduled round may upgrade its convo-quiet to convo-said; Klasso messages read only as a
  preview are not recorded or compared; failed writes still retrying do not count as handled days.
- Calendar edits by Gideon (own_cal): convo-cal and confirm-card writes record request_id / day / sentence / source thread.

## Duplicate-handling check

1. Readers: Gmail = gmail-watch + convo-cal + caldiff; Klasso = klasso-watch + notification mail + convo-cal; school
   notices = EXS + Klasso.
2. Teacher mails join the entry graph, no new watcher; the Klasso paths reconcile through the ledger.
3. Keys, fingerprints and own_cal: above.
4. Replay test `services/gmail_watch/test_entry_replay.py` (three messages become one, in either order).

## Existing options evaluated

- (1) cross-checks in each watcher (shown to leak); (2) message bus (Redis Streams / NATS); (3) shared local ledger +
  LangGraph entry graph. (3) needs no resident service or port and nothing leaves the machine; LangGraph is MIT.
- Conclusion: (3): each source keeps its own reading, dedup and retry; only "same event / one message" moves to one place.

## Truth, derivation, fallback

- Truth remains Gmail / Klasso / iCloud family calendar; the ledger only serves dedup and composing; if lost, each watcher's own
  dedup applies (more pushes, none missed). `service-health` still watches gmail-watch / convo-cal / klasso-watch.
- Times are computed in America/Vancouver; wait time, snippet length and retention are code constants (`GMAIL_WAIT_MIN`,
  `BODY_CAP`, `KEEP_DAYS`).
- The entry graph calls no model; branch models go through the runner, all failing → each original fallback (retry / no write,
  no push).

## What may change / what to do on errors

- Caldiff card notes / own_cal: `caldiff-own-cal.md`.
- Broken ledger: moved to `ledger.bad-*` and started empty. To replay a mail: delete its keys (`Ledger.forget`), then
  `gmail_watch/watch.py --forget/--rewind`.
