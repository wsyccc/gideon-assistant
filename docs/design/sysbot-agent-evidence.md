# System-bot investigation agent: code-verified evidence

> Parent: exit gate, step 5 of `sysbot-agent.md`. Code: `services/feishu_bot/evcheck.py` (`Checker`), wired into `sysagent.problems / parse / investigate`; tests: `test_evcheck.py`.

## Why

The exit gate used to check only that `evidence` was a non-empty list of strings. A model restating the notification card, or inventing "the log says …", passed as a diagnosis; with `action=fix` and the owner asking for a cause, it went straight to the fixer, which creates a backlog item and auto-dispatches. Invented evidence could trigger an automatic fix.

## Evidence format (required by `sysagent.PROMPT`, verified item by item)

| Kind | Shape | What code verifies |
| --- | --- | --- |
| File | `{"file": full path, "quote": verbatim line, "saw": plain words}` | After resolving symlinks the path is inside **the readable dirs given to the agent this time**, not denied (secrets / links / dependency dirs), a regular file, ≤64MB; `quote` (whitespace collapsed, surrounding quotes stripped, ≥6 chars) occurs verbatim in the file (streamed in overlapping chunks with incremental UTF-8 decoding; the JSON-escaped `\uXXXX` form also matches). Relative paths are tried against each readable dir. |
| Screenshot | `{"file": image path, "saw": what the image shows}` | Images cannot be quoted, so only existence inside a readable dir is checked (.png / .jpg / .jpeg / .webp / .gif / .bmp) → counts as display evidence. Whether it counts as **file evidence for a fix** is separate (`Checker.anchored`): `saw` ≥4 chars after stripping quotes; it is **the exact screenshot file registered on the notification** (`anchors` = the notification's `evidence_paths` **at push time**, not later category registrations, `~` expanded; a registered directory does not count); **file sha256 = the notification's recorded `evidence_sha`** (missing / mismatch = replaced, does not count); if the notification has a push time `ts`, mtime is within [ts−1h, ts] (later = overwritten by a later run). `ts` may be a number or numeric string; missing / unparseable = cannot tell whether it is this run's image → does not count. Only file entries count: evidence dirs are shared by several jobs and fixed file names get overwritten, so dir + time window cannot be bound to a specific run. |
| Proxied result | `{"read": capability, "quote": result text}` | `quote` occurs in a **successful** run of **that capability** this round, within the part actually placed in the prompt (`_with_reads` records `(capability, the slice the model can see)` into `Checker.reads`; each `result` is cut by serialized position and results truncated by `READS_MAX` count only for their visible prefix (`_seen_results`, ⛔ never search the whole blob). Only visible **leaf values** count (`evcheck.seen_values`: positions computed from default `json.dumps` layout, a value cut mid-way keeps its prefix, numbers / booleans verbatim; keys / JSON structure such as an empty `"results": []` do not count; layout mismatch = no; values are `\x00`-separated so quotes cannot span values). Request args, exceptions and `status=failed` receipts are not recorded; impersonating another capability does not count; the list is cleared when the prompt is rebuilt on escalation / rejection, so a previous tier's results are not evidence for this tier. |

Bare strings, items without a source, git command output, and memory / card text do not count (git history must quote the corresponding file in the repo). At most the first 12 items are checked.

## Verdict

- None verify → fail; the reason names the item (e.g. "quote not found in run.log") and the tier is rejected / escalated like any other exit-gate failure.
- Some verify → pass; `Answer.evidence` keeps only verified items, shown as `path "verified quote": saw`.
- `saw` is the model's interpretation; whether it matches the quote is semantic and cannot be judged by code (a true but unrelated quote plus an invented `saw` would pass). So with `action=fix`, `fix_note` ends with a "verified evidence" section (first 6 quotes, file / screenshot items before proxied results) and the fixer starts from real quotes, not just the model's conclusion.
- Odd model paths (NUL bytes, link loops) just fail that item; ⛔ they must not crash the investigation.
- **Fix** (`action=fix`, or `todo_for_alex` matching `MANUAL_RE`, rewritten to fix) → additionally needs at least one **file evidence** item: a verbatim quote from a text file, or a matching screenshot (table above). Search results alone, an arbitrary PNG in a readable dir, or a screenshot without `saw` cannot trigger an automatic fix (still shown in an ordinary answer).
- `problems / parse` without `check` = no verifiable source, nothing counts (fail closed). Each `investigate` / Elsa investigation builds one `Checker` via `sysagent.checker(ctx, dirs, deny)` (with the notification's evidence paths + push time); evidence is **verified once** (`_gate` → `_answer` share the result), ⛔ never re-verified (log rotation in between could yield fix-without-evidence).
- Streaming match: collapse whitespace first, then keep the chunk tail (⛔ the other order loses the head of a quote across an overlong whitespace run).

## Known limits

- It verifies that the quote exists in the file, not that the model read it: if a quote also appears in the prompt (thread context) and in the file, the model can copy it. Screenshots are checked only for existence + origin + hash + time. Pushers hand over this run's screenshots via `evidence_files` on `notify.owner_push` (check-in failure notifications: this app's prefix, shots after the `--since` recorded once the device lock is held, `cli.run_shots`; none without a start time). `notifyfeishu.snapshot_evidence` accepts only images inside the category's `evidence_paths` dirs (links judged by real location) and copies them before sending to a read-only snapshot `<state dir>/feishu/evshots/<time>-<hash prefix>.<ext>`; the snapshot path goes into `evidence_paths` and its sha256 into `evidence_sha`. Snapshots do not change when the original is overwritten; another app's images in the same dir are not registered and do not count. Notifications without screenshots still carry only dirs → screenshots are not fix evidence. Snapshots are kept 30 days. Whether image content matches `saw` cannot be judged (hence screenshot-only evidence must be the notification's own).
- Substring checks only; ⛔ file contents are never printed or returned. Quotes from denied files (including secret-looking content) never count.
- The reply (`render`) still shows the model's `what_happened`, not the verified quotes (open item).
- An overly long `fix_note` can be truncated downstream, losing the "verified evidence" section (open item).
