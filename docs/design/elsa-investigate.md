# Elsa notification threads: root cause + backlog filing

Goal: when the owner talks to Elsa inside a notification thread, she should locate the problem the way the dev main
session would and file a backlog item for the dispatcher to fix, instead of answering "the cause is unclear".
Code: `services/feishu_bot/elsainv.py`; `bot._elsa_investigate` intercepts the message on the Elsa branch before the model.
Flow diagrams of each step: `elsa-investigate-flow.md` (graphs `elsa-investigate` / `elsa-file`).

## Flow

- **Trigger (code, `wants`)**: owner only (the spouse stays on the normal conversation), only registered notification
  threads (`notify_ctx.json` has the root message), and in groups only when Elsa is @-mentioned. Triggers on
  "root cause / research / troubleshoot / file a backlog item / hand to dev", or "why / what happened" + a problem word
  (empty / wrong / not pushed / duplicated / again ...). "No need to check / don't file" does not trigger; "why so
  expensive" (a question about the mail's content) does not trigger.
- **What it may read**: logs pre-selected from the notification's `service` in `config/services.toml` + code next to the
  entry script (no tests) + `HINT_CODE` (gmail-watch -> imapfetch / watch); the original mail (notify_ctx.mail) is
  pre-read via `gmail.read_thread`. Readable scope is shared with the system bot (`sysagent.roots` + `secret_files`:
  files whose name / content look secret are denied individually).
- **Three tiers Qwen -> Codex -> Claude**: Qwen cannot read files, so code assembles secret-checked (`readable`) log
  excerpts (6 lines around the notification title) and numbered code (16k chars total) into the prompt, redacted
  before sending (the local model runs on another machine). Evidence is verified verbatim by `evcheck`; unverifiable /
  unsure / asking for material -> escalate to `sysagent.investigate` (`persona` swapped to Elsa, `extra_keys` returns
  backlog_title / acceptance / existing, prompt includes pre-selected sources and related backlog items).
  All tiers fail -> `honest`: say what was read, invent no cause, file nothing (never "not figured out yet", never ask
  for material).
- **Filing (`file_backlog`, via the executor with read-back)**: requires at least one verified quote from a source log
  to file or note; never writes if a new message arrived in the thread mid-investigation; `failed` retries with a new
  request id, a failed queueing is re-queued next time; an item from this thread that was done and broke again = a new
  generation; the same matter already open only gets a note (`backlog-dedup.md`).
  - **Filing needs the owner to say so clearly** (`authorizes_backlog`): anything conditional (「若确认…」 "if confirmed", 「是代码问题的话」 "if it's a
    code problem", 「需要改就写」 "file it if it needs changing") or asking to see it first (「等我看过再写」 "file it after I've looked") never files
    automatically; it only investigates or posts a button card. An ordering such as 「查根因然后写排期」 ("find the root cause, then file it") does file.
  - Needs a fix -> `backlog.add` (bug / P1 / auto; notes carry the `Elsa 通知话题 <root>` ("notification thread") marker, the owner's words,
    root cause, verified evidence) + `queue.add` to the dispatcher.
  - The model names the same issue (must be a code-supplied candidate: active, or same-service done within 14 days)
    -> `backlog.note`, no new item. Named item already done but still broken = recurrence -> file new and link it.
  - `ops.risky_text` hit -> filed, not queued. Request ids are pinned to the thread root; `elsa_inv.json` maps thread
    -> item id, so asking again returns the same id. Unknown results are reported honestly and never re-run.
  - **Re-queueing** (last queue failed, or the thread record was lost after filing and the item is found by marker):
    only when **this** run says action=fix (otherwise say it was not queued). Risk is judged on this run's title +
    acceptance + full notes + the old item's title / acceptance / notes (checking only the old item misses newly added
    authorization / spending needs). If the old item is not among candidates, read it by id; unreadable -> do not
    re-queue. A risk hit is not recorded as risky; it stays failed and is re-judged next time.
  - `backlog.add` unknown with no id -> thread records `status=unknown` (empty id); later asks reply "result unknown,
    not resubmitting" without calling the executor (same request id with new params would be rejected).
  - Never changes code or writes to real systems.
- **Reply**: three sections + "detail: evidence file:line「quote」; fix: ...", passed through the plain-language gate;
  an acknowledgement is sent first (cloud tiers take minutes).

## Build vs reuse (`workflow.reuse-before-build`)

- A: reuse the system bot's investigation chain `sysagent.investigate` (Codex -> Claude read-only inspect tier, secret
  deny, code-verified evidence). In-repo, already validated readable scope and deny list. **Chosen.**
- B: give Elsa's Qwen tool loop a file-read tool. Would need a second secret policy for arbitrary code / logs; rejected.
- C: external agent framework (e.g. OpenHands, MIT). Needs separate accounts / sandbox and bypasses the runner; rejected.
- Result: a thin layer (trigger, source pre-selection, local pre-read, filing) on top of A.

## Sources of truth

- Notification context = `notify_ctx.json` (by thread root); service sources = `config/services.toml`; backlog = the
  gideon DB on the NAS (read / written via the executor).
- Thread -> item id in `<state dir>/feishu/elsa_inv.json`; backlog notes carry the thread marker so a lost record can
  be recovered.

## Derived facts

- Candidates are re-read every time: active + same-service items done within 14 days, ranked by relevance, with
  separate quotas for active and done items (`candidates`).
- Request id = thread root + generation + step + failure count (`file_backlog`); no timestamps stored.

## Agent fallback

- All tiers fail -> `honest`; investigation crashes -> fall back to Elsa's normal conversation. Registered in
  `config/agent_uses.toml` as `elsa-investigate`.

## Future changes / troubleshooting

- New services often have their root cause in other modules: add them to `HINT_CODE`. If a code file is unreadable,
  check `sysagent.content_secret(path)` first (secret-table key constants can be mistaken for secrets).
- Codex inspect can be slow (600 s timeouts observed).
