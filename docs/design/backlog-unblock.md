# Stuck backlog items unblock themselves (backlog unblock)

Why: the worktree report called items "stuck" that weren't:
(1) an item blocked waiting for a confirmed real reply already had a succeeded `gmail.send_reply` receipt that nobody checked;
(2) items blocked on "dependency X blocked / fix X first" whose dependency had long been done weren't released;
(3) a dropped item's worktree commits that should never be pushed were reported as "not uploaded" (fix in `diskclean.md`).
Source of truth: `src/gideon/dev/unblock.py`; feature card `docs/features/backlog-unblock.md`.

## One round (`bin/gideon-dev backlog unblock [--execute]`)

Scheduled job `backlog-unblock` (server daily at 16:xx UTC, `config/services.toml`; executor receipts are in server's local `gideon.db`). Lists only by default; `--execute` writes / pushes.
Only status=blocked items, looking at the reason of the **latest** block and the notes after it:

| Kind | How recognised | Action |
| --- | --- | --- |
| Dependency | reason has 「依赖 / 依赖的排期 / 先修 / 先做 / 等 <bl-id>」 (depends on / fix first / waiting for; `DEP_RE`; including `dispatch._propagate_blocked_deps`'s 「依赖的排期 X 已 blocked」) | if every id in the reason ∪ structured `depends_on` was done **after** the block and isn't a dispatcher park marker (done but unverified) → reopen, note 「依赖 X 已 done,自动解卡」, for auto items add 「回派活队列」 and clear the park marker (`dispatch.release_if_reopen_landed`, as CLI reopen); a dropped dependency → push Alex once "drop or change the dependency", note `〔已通知〕`; dependencies done before the block = blocked for another reason, leave it |
| Awaiting live proof | reason starts with 「等实测」 (waiting for a real test), or `〔判据 …〕` (criterion) added after the block | criterion met → auto done (evidence = receipt / read-back, through `done_gates`); gates refuse → push once "met, can close", note `〔已推可关〕`; criterion written but unmet → wait; written but not decidable this round (receipt DB unreadable, read-back rc≠0) → error, rc 1, ⛔ no push (svchealth watches persistent errors); no / bad criterion for 7 days → push one reminder (the first sentence after 「等实测:」 = what Alex must do), note `〔已提醒〕` |
| Other | 「主会话:…」 (main session), waiting for Alex to decide, etc. | untouched |

**Criteria** (`--until`, on `backlog block` / `backlog note`; validated by code, normalised and appended to the text):
- `cap=<capability> [actor=<identity>] [principal=<kind or kind:id>]`: a local receipt where the capability `succeeded`, `created_at` not before the block, actor / principal matching (principal `feishu` matches `feishu:*`).
- `run="<read-only capability> k=v …" expect=<substring>`: run with `bin/gideon run` once a day; rc 0 and output contains expect. ⛔ No write capabilities, ⛔ no `--options`:
  every evaluation re-checks kind=read against the registry (hand-written `--text` that bypassed `--until` is blocked too; without a registry nothing runs).

```bash
bin/gideon-dev backlog block bl-xxxxxxxx --text '等实测:下次 Klasso 老师消息在话题里让 Elsa 帮你回' --until 'cap=school.klasso_reply principal=feishu'
bin/gideon-dev backlog note bl-xxxxxxxx --until 'cap=gmail.send_reply principal=feishu'     # add a criterion to a blocked item
bin/gideon-dev backlog unblock            # list only
```

## Idempotency and read-back

- Every write through `Backlog.transition` is checked with `read_back` (status / marker note really in the DB); only in outbox = pending, rc 1, judged again next round from DB state.
- Reread the item before executing: status no longer blocked or latest block time changed → skip (a person unblocked / re-blocked it).
- Pushes go through `notify.owner_push` (category `dispatch`), request_id = `unblock-<id>-<action>-<block time>`; a succeeded / unknown receipt → report status only ⛔ no repush;
  failed (before side effects) takes `~2`, `~3` (the executor only replays failed for the same id). The marker is recorded only on success / unknown; markers count only after the latest block; a re-block starts over.
- Auto-done evidence: `实测:server 执行器收据 <time> <capability> succeeded actor=… principal=… request_id=…;<code part>;不用图:…;坑: 无新坑 — …;知识: 无新知识 — …` (protocol markers).
  Code part: this machine has the `dispatch/<id>` branch or the item's worktree → 「派活分支 / worktree 提交 <sha>」 so donelanded verifies it is in origin/main
  (not in → refused → push the can-close card); not on this machine (dispatched on friday / branch removed) → the latest origin/main commit mentioning the item id;
  neither: ops items write 「无代码提交」 (no code commit), others push the can-close card (⛔ don't paper over). Done gate "cannot fetch origin" → skip this round, ⛔ no card.
- cap criteria ignore receipts pushed by this module (request_id starting `unblock-`), so `cap=notify.owner_push` isn't satisfied by its own reminders.
  The same evidence gates as `backlog done` (`done_gates`: finding receipt → merged duplicate requirements each accounted for, `backlog-dedup.md` → commit in origin/main → graph receipt); `review.done_gate` looks at the caller's current branch, so it doesn't apply to a scheduled job on the main checkout.

## Existing-solution review

- Candidates: (1) GitHub / Jira "blocked by" auto-unlock (closing the dependency unblocks); (2) Linear blocking relations; (3) build it.
- Maintenance: (1)(2) are built-in features of hosted platforms, active; but the backlog source of truth is the gideon DB on the NAS (`backlog-db.md`), not those platforms.
- License: (1)(2) commercial SaaS (limited free tier); (3) no new dependency.
- Security: (1)(2) require syncing the backlog to an external platform; "awaiting live proof" needs server's local executor receipts, which platforms can't read.
- Conclusion: build it — dependency unlocking is a few dozen lines of criteria and live proof needs local receipts; no platform can or should do it.

## Source of truth and periodic review

- Item status and logs: NAS gideon DB (`Backlog.items` / `read_back`); receipts: server `~/.local/state/gideon/gideon.db`; park markers: `dispatch.parked_marks()`.
- Each round's output goes to `~/.local/state/gideon/unblock/unblock.log`; `svchealth` watches it with `max_silence = 3d`.

## How changing facts are derived

- "Dependency done after the block" compares the latest done in the dependency's log (`updated` if no log) with this item's latest block time.
- "7 days" counts from the latest block (`REMIND_DAYS`); so does a criterion's "not before the block".

## Agent fallback

No model: all criteria are deterministic. Undecidable never changes status; after 7 days it goes to Alex (the reminder says what to do), ⛔ no guessing.

## Future changes / failure handling

- A new "waiting…" phrasing `DEP_RE` misses → add to the regex with a replay test; ⛔ don't widen to "any item id in the reason is a dependency" (a leftover mention of an id isn't one).
- A correction item with its criterion met but auto done blocked by the finding receipt → push the can-close card; the main session adds the pitfall id and marks done.
- To stop: remove the entry from services.toml and `deploy apply`; to exclude one item: re-block it as 「主会话:…」.
