# LangGraph checkpoints, continued: secret criteria, side effects, self-test, migrating flows

> Main page `docs/design/graph-checkpoint.md` (usage, storage, secrets, cleanup, existing options).

## ⛔ No secrets / tokens in state

The saver's `put` / `put_writes` run `graphpg.secret_problem` first: a key name that looks like a secret (password / secret /
token / api_key / authorization / cookie / credential / private_key, except ending in `_name` / `_ref` / `_id` / `_path` /
`_file` / `_count` / `_kind` — a secret's name and location are not secrets) with a non-empty value, or a value like Bearer /
sk- / private-key block / GitHub / Slack / AWS / JWT → FlowError, nothing written, the message gives the position, not the
value. bytes are decoded leniently and checked; dataclass / pydantic / `__dict__` objects are walked, each once; nesting beyond
`MAX_DEPTH` cannot be checked → refused too. Keep a secret's **key name / file path** in state and read the value in the node.

## Side-effect nodes and checkpoints

Checkpoints only track how far the flow got; idempotency stays with each node: record state + request_id first, read back by
request_id on re-entry, ⛔ never rely on checkpoint replay to write. Put side effects before and after interrupt in different
nodes: resume re-enters only the interrupt node, earlier ones are not rerun
(`test_killed_process_resumes_from_interrupt_without_replay` really SIGKILLs a subprocess and resumes).

## Edge cases (run_thread / cleanup)

- Registered running / interrupted but checkpoints gone (deleted by something other than prune) → FlowError for a human, ⛔ not
  run from scratch as a new thread (side effects would replay).
- A pruned tombstone after someone ran outside `run_thread`: a repeat trigger sets done again but ⛔ no checkpoint_id (NULL), so
  cleanup never deletes it.
- `forget` counts remaining rows in all three tables (`delete_thread` is three separate DELETEs).
- Lock found lost only after deleting: still recorded deleted / left, plus an errors entry (rc 1).
- thread_id / schema checks use `fullmatch` (`$` in `re.match` accepts a trailing newline: `"id\n"` would start another thread
  and then hit the DB CHECK when registering).
- Process killed mid-node: the lock goes with the connection, a new process re-enters the unfinished node (its side effect runs
  again — hence request_id + readback); locked by `test_killed_mid_node_releases_lock_and_reenters_that_node`.

## A graph without checkpoints inside a checkpointed one

A subgraph inherits the parent's checkpointer and `durability="sync"`: callbacks / objects in state cannot be stored
(TypeError), and turning checkpoints off raises in langgraph 1.3.3. Run one-shot graphs with `FG.invoke_detached(app, state)`
(empty context, nothing inherited).

## Live self-test

`bin/gideon-dev graph selftest [--keep]` (covers "killed while waiting"; mid-node kill is the test above): runs a sample graph
on the real DB, "prepare (side effect) → wait (interrupt) → apply (side effect)": child A reaches interrupt and is SIGKILLed;
child B resumes with `resume="do"` to done; child C re-triggers the same business id (expects `ran=False`); each side effect
appends a line to a temp counter file; then the `thread` row and checkpoint count are read back and judged by `graphops.judge`
(each side effect exactly once, read back done), and the thread is deleted by default; on trouble (hung child / timeout) it also
kills children, removes the temp dir and cleans up. ok rc 0, else rc 1; unreachable / not migrated rc 2.

## Closing sweep `open_threads`

`saver.open_threads(flow)` → ids of that flow's unfinished (running / interrupted) threads (same name on both savers; PG reads
`gideon_graph.thread`), plus those with checkpoints but no registry row (killed during the first run; threads holding the lock =
first run in progress, not listed). When a business object is changed outside the graph (withdrawn / deleted / superseded), its
thread would stay in interrupt forever and cleanup cannot delete it: the owner sweeps each round and wakes threads whose object
is no longer theirs so they reach END (resale publishing `publish._sweep`).

## Graph version

Each checkpoint's metadata records the writing graph's signature `SIG_KEY` (`graph_sig` = hash of node names + edges + branch
exits). Before continue / resume the resume point is computed from the **raw checkpoint** (nodes whose trigger channel
`branch:to:<node>` has a value; ⛔ not `get_state().next`, which uses the current graph, so after a rename the old point vanishes
and is judged done): not in the current graph → FlowError + error log, registry untouched; signature changed but all points
present → warn and run (normal for code changes, ⛔ do not void all waiting cards). Fix: restore the node name, or verify by
hand and clean up the thread.

## Migrating existing flows

Flows that add interrupt use this directly. A flow that used a state file as checkpoint: the business id stays as the second
half of thread_id; import the old file once, or let in-flight runs finish before switching.

## Cleanup rules

- `bin/gideon-dev graph prune [--days N] [--execute]`: deletes only threads **done for N days** (default
  `[graph].keep_done_days`) whose checkpoints are no newer than the registered `last_checkpoint_id` (written again outside
  `run_thread` → kept; ids compared, not times). running / interrupted are never deleted. Before deleting it takes the thread
  lock (running ones skipped as busy) and rechecks inside it (ran again since listing → changed), then reads back the remaining
  checkpoint count: 0 → row becomes a `pruned` tombstone (the same business id will not rerun from scratch), ≠0 → left, retried;
  a failed delete goes to errors and the next continues; left / busy / changed / errors → rc 1; `--days` < 1 refused; DB error →
  rc 2 with a one-line reason.
