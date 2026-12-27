# Atomic claim of family messages (msgentry/claims.py)

> Main page `msg-entry.md` (entry graph node `claim`); Gmail side: `gmail-watch-flow.md`. Code `src/gideon/msgentry/claims.py`,
> table `gideon.msgentry_claim` (migration `src/gideon/dev/backlog_sql/0033_msgentry_claim.sql`), tests `tests/test_msgentry_claims.py`.

## Problem

When the Gmail fallback round overlaps a klasso-watch round, each does "check ledger → push → record", with no claim between check and record: both find nothing and each pushes.
Design decision: claims go into the NAS PG with a unique event-key constraint, `INSERT … ON CONFLICT DO NOTHING`
+ `FOR UPDATE SKIP LOCKED`, ⛔ no file locks / in-process judgement; one truth for all machines.

## How

- **Event key**: the same prefixes as the ledger (`ledger.PREFIXES`), plus `klasso.body:<conversation>:<normalised full-text fingerprint>` (`body_event_key`) —
  both paths can compute it for a Klasso conversation message: klasso-watch from the API text, Gmail from that message's full text in the notification mail (`watch.mail_segments`);
  normalised like `ledger.norm` (newlines / zero-width spaces / curly quotes don't matter). Too short / over `BODY_CAP` / no conversation → no claim (old path).
- **Claim** (one transaction): `INSERT … ON CONFLICT (event_key) DO NOTHING` inserts pushing (with `expires_at = now() + TTL_S`);
  then `UPDATE … FROM (SELECT … FOR UPDATE SKIP LOCKED)` takes over expired pushing rows (claiming process crashed) and leftovers of the same request_id;
  finally reads back who owns the keys. All keys held by another source / request_id: all done → `taken`, don't push; some still pushing → `busy`,
  no push and no finishing this round, check its outcome next round (it releases on failure / expires → I take over), ⛔ never assume it was pushed.
- **Resend**: `klasso.body:` keys have no time; a done row older than `BODY_SAME_S` (= ledger `MSG_NEAR_S`) can be re-claimed — a teacher resending the same sentence days later is pushed.
- **Settlement**: pushed → done (kept `KEEP_DAYS`, so the other path doesn't push); not pushed (chat-calendar branch unfinished) → delete own pushing;
  partly pushed (some recipients not reached) → keep pushing for own next round with the same id; others take over after expiry. If a node raises after claiming (ledger busy / branch / push):
  `run()` finishes by progress (pushed → done / partly → keep / not pushed → release); the same source's next round goes dup and records done with the same id (crashed before recording done).
  `done` only changes its own rows; mismatch (expired and taken over) returns False and logs.
- **DB unavailable** (unreachable / unknown result / unreadable / config unreadable): `claim` returns None and the entry graph takes the old path (ledger snippet check) — push extra rather than miss;
  a successful push still records done by the same id (the INSERT may have committed with an unknown result, ⛔ don't leave an orphan pushing).
- dry-run / file mode / tests: `MemoryClaims` (an in-process lock simulating the unique constraint), ⛔ never writes the production table.

## Users

- Gmail: the Klasso notification-mail fallback (`entry` in `gmail-mail`, `fb_push` in `gmail-defer`) claims by each message in the mail; taken → finish as covered by klasso-watch (add calendar line), busy → next round.
- klasso-watch: claims push units by each message's text before pushing — **wiring belongs to gideon-calendar** (it owns klasso-watch), scheduled in progress; until then the claim table only acts between two Gmail runs, cross-source overlap still relies on ledger snippets.

## Existing-solution review

- Candidates: (1) NAS PG table + unique constraint (this page); (2) PG advisory lock; (3) file lock (the flock of ledger.json); (4) Redis SETNX.
- Maintenance: (1) same DB and migration chain as backlog / dispatch, runtime account exists; (2) the lock follows the session, psql is one connection per call and releases at once, can't keep a long "pushed, don't push" record; (4) another service.
- License / cost: all free; (1) no new dependency.
- Security: stores only event keys (conversation id + fingerprint), source, request_id, no text; DB on the LAN, the runtime account reads / writes only this table.
- Conclusion: build (1) — a PG unique constraint; (3) rejected (works on one machine only), (2)(4) can't keep long records / need a new service.

## Source of truth and periodic review

Claim truth = `gideon.msgentry_claim`; the ledger (snippets, items, own calendar edits) stays in `ledger.json` (moving it into the DB is a separate item, see progress).
`TTL_S` / `KEEP_DAYS` are in `claims.py`. To investigate: `SELECT * FROM gideon.msgentry_claim ORDER BY claimed_at DESC LIMIT 20;`.

## How changing facts are derived

`TTL_S` (30 minutes) is far above one push + read-back (seconds) and below the Gmail grace (60 minutes): a crashed claim is taken over within the other side's next round or two.

## Agent fallback

All code (unique constraint + fingerprint), no model.

## Future changes / failure handling

- Once the whole ledger is in the DB, the claim table can merge into the same items table (event_key as key) and this page becomes a pointer.
- Claim table unreachable for long: the log says 「认领表不可用」 (claim table unavailable); behaviour falls back (both paths may push once each); fix the DB connection first (transport in `config/backlog.toml`).
