# Pool pending queue flush_spool

> Split out of `pool-client.md` (8KB page limit). Code `src/gideon/agents/poolclient.py`, locked by `tests/test_pool_client.py`.

- Any `PoolError` (unreachable / key rejected / no address) = stop, unsent entries go back to the head; a stop other than unreachable returns with `error`=class name (no raise); unexpected exceptions also merge back before raising, ⛔ no claim file left.
- Claim: under lock the whole queue is claimed as a unique `pool-spool.jsonl.claimed-<pid>-<random>` (⛔ never overwrite another's), the new claim file written before deleting the old; each sent / dropped entry is removed from the claim file (a crash doesn't resend); merge back via 0600 temp file + rename.
- Expiry by heartbeat: a background thread touches the claim file every `CLAIM_STALE_S/4`; only no heartbeat for `CLAIM_STALE_S` (600s) means a dead process, merged back by the next flush; once another process takes over the claim file, the original stops (`error=ClaimLost`).
- Only bad lines (not JSON / no tool / args not an object / not UTF-8 encodable) and `PoolToolError` entries are dropped; unexpected exceptions in `call()` lose no entry.
- At-least-once semantics; known narrow gaps and follow-ups: a tool name with surrogate code points jams the head; failed claim update after confirmation / publish-before-delete / .tmp leftovers.
- Evaluation: no selection to make (exception handling for a local file queue), Design-Eval: n/a.
