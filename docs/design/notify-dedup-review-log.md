# Bark push dedup: pitfalls found in adversarial review

## Extra shell-gate blocks (`shellgate.py`, `bypass` family)

The hard gates already make these actions useless, but "trying to bypass" is itself a violation signal, so the shell layer refuses to run them (see the `shell-gate`
card): `_state_rm` (`rm ~/.local/state/gideon/onboard|notify/…`, `gideon.db` itself, the whole state dir);
`_dispatch_env_tamper` (assignment / `export` / `unset` / `export -n` / `env -u`/`--unset`/`-i` touching
`GIDEON_DISPATCH_SESSION`, blocked regardless of value); `_state_dir_redirect` (`GIDEON_STATE_DIR`/`XDG_STATE_HOME`
set to a new value **and** the same command invokes `bin/gideon` — both variables have legitimate uses, e.g. isolating `bin/gideon-dev`
dispatch/relay bookkeeping for real-machine tests, so they are suspicious only together with `bin/gideon`).

> The final architecture, the two hard gates and the shell gate are in `docs/design/notify-dedup.md`. This page keeps only the review findings
> (`bin/gideon-dev review`, iterated until clean, each round reviewing the previous round's fixes) so future editors know which pitfalls were already hit — ⛔ do not reintroduce them.

## Pitfalls fixed (do not reintroduce)

1. `_recent_duplicate` treated dedup-short-circuited receipts as anchors for "really sent", so the window kept renewing and nothing would ever be sent again → `_is_real_send` excludes `deduped` records.
2. Session quota must count `unknown` results; and since `send()` may raise before the handler can report back, attempts are persisted in a separate `capability_attempts` table **before** `send()`.
3. `send()` must pass `side_effect=True`; otherwise a transport error looks side-effect-free and allows duplicate pushes.
4. `GIDEON_DISPATCH_SESSION` must not be changeable by the session itself: `_dispatch_env_tamper` covers assignment, `unset`, `env -u VAR`, `env -uVAR` (attached GNU short option), `--unset[=]VAR`, `export -n VAR`, and `env -i`/`--ignore-environment` (clears everything without naming it).
5. `_state_rm` must cover `gideon.db` itself (where dedup records live), not just the `onboard`/`notify` subdirs.
6. Detection scans only `lx.items` (`_raw_word_segments`), never the raw `layer.text`; otherwise editing shellgate.py itself (which mentions these words literally) would block itself. Heredoc bodies / quoted content are not in that list.
7. `bark_push.py`: an HTTP timeout returns `{"ok": false}` without `status`; only results with `status` are definite rejections (`BeforeEffectError`), the rest are `RemoteOutcomeUnknown`.
8. `_state_dir_redirect` (pointing the state dir at a fresh directory = an empty receipt store, more thorough than changing `GIDEON_DISPATCH_SESSION`) is judged across all shell layers at once: in `GIDEON_STATE_DIR=x bash -c '…bin/gideon…'` the assignment is outer and the call inner. It also recognizes equivalent invocations via `_calls_gideon_cli` (e.g. `bin/gideon-python -m gideon.cli run …`, which is what `bin/gideon` wraps).
9. `_session_attempted` looks back 30 days, not 48h: relay continuation / rate-limit backoff can rarely stretch past a short window.
10. `_remote.py`: `rc==255` alone does not prove the remote side did nothing — the connection may drop after the script ran. Only stderr text that explicitly says the connection was never established (`Connection refused`/`timed out`/`No route to host`/`Could not resolve hostname`/`Network is unreachable`, `_NEVER_CONNECTED_RE`) downgrades to `BeforeEffectError`; absence of output proves nothing.
11. `_is_real_send` must include `running`: a process killed after Bark accepted but before `finish()` persisted leaves a `running` receipt, and a new `request_id` would otherwise push again.
12. `_raw_word_segments` deliberately skips `_strip_head` (so `env` is not consumed) but must still skip leading `NAME=value` prefixes: `FOO=1 env -u GIDEON_DISPATCH_SESSION …` would otherwise pass. `_skip_leading_assignments` skips assignments only, never `env`.
13. **[high]** Once `running` counts as "really sent", `_recent_duplicate` must exclude **the current call's own row**: `Executor.execute` inserts a `running` receipt via `store.begin()` with this `request_id` **before** calling the handler, so without excluding `r.request_id == ctx.request_id` every call deduplicates against itself and nothing is ever pushed. Unit tests calling `owner_push` directly (not via `Executor.execute`) cannot see this; it was reproduced with a real `core.executor.Executor` + real `Store`. Lesson: reproducing it with an unmarked production-style `Executor` call actually pushed a test message to the owner's phone — run such checks in dispatch-marked sessions.

Not changed: "`_is_real_send` treats every `unknown` receipt as sent" is the repo-wide `safety.write-needs-readback` philosophy, not a notify-specific defect.

## verify_push readback for dedicated groups
Every Feishu-exit delivery must have a message_id; dedicated-group categories (with `chat_id`, e.g. exs) additionally need a post-send readback by id with `readback=ok`, otherwise unknown (⛔ no rerun). See `docs/design/notify-feishu.md`.
