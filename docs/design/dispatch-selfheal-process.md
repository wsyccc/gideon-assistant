# Dispatch self-heal: stuck dev workflow gates aren't reported to the owner

> Detail page for the PROCESS row in `dispatch-selfheal.md`. Code: `selfheal.PROCESS_GATES` / `gates_for` / `real_asks` / `_drop_holed`,
> `dispatch.HEAL_PROCESS_PROMPT` / `PROCESS_HINT` / `PROCESS_HINT_SHARED_TREE`; tests `tests/test_selfheal_process.py`.

Motivation: two blocks (review round count / defer refused / not pushed) were the dev workflow gates' own problems, yet because the raw text contained "旧预览误授权"
(old preview wrongly authorized: a defect description) and "Alex 本人两处验收待发布后" (Alex's two acceptances after release: future work) they hit human-action words and were pushed to the owner on the spot; the second card also masked hashes into the broken sentence
"从独立 worktree 的 接续,代码版本" ("from the separate worktree's  continue, code version"). Design decision: a tripped gate is not a reason to stop — the session should keep fixing, and the owner shouldn't get a report.

## Criteria

- Workflow gates (`PROCESS_GATES`; gate names are plain words, ⛔ no terms like origin/main that the notification outlet would mask / send for rewriting):
  - review round count; backlog defer refused; done gate refusing (recognizes the CLI's "⛔ done 拒绝 / 拒收", done refused).
  - not pushed: `not-landed`, landed rc 1, verification failure `not_pushed`. If the push state in the same text is **unjudgeable** (landed rc 2 / unknown,
    failure `git_error`, `_PUSH_UNKNOWN`) this gate is removed even if "push 被拒" (push rejected) is written — the redispatch would push again, and repushing with an unknown result is a side effect.
  - pre-push failed.
  - Regexes match the "stuck" form, ⛔ not bare words: "done 闸已放行" (done gate passed) and "landed HEAD rc 0" mean it passed.
- No hard error (`_HARD_FAULT`) and no **real ask** (`real_asks`): each human-action word is checked —
  - immediately preceded by "误 / 错 / 越 / 免 / 无需 / 不用 / 不必 / 绕过 / 防止 / 避免" (wrongly / no need / bypass / prevent …) it describes a defect and doesn't count; ⛔ "未" (not yet) is not in that list
    ("token 未授权", token not authorized, often really needs re-authorization).
  - a comma clause saying "待发布 / 上线后再…" (after release / go-live), or starting with "再 / 才" (then) right after "…上线后，" (after go-live,), is future work and doesn't count; ⛔ never carried across commas to
    other clauses; ⛔ never covering strong asks like login / authorization / decisions in the same clause (`_HUMAN_STRONG`: "需要 Alex 登录以便发布后再验收", Alex must log in so acceptance can follow release, is still reported).

## Ordering

Judged after DEPLOY / awaiting-live and before main-session (sessions often phrase these as "主会话:…", main session:). Round count / defer / done are also judged before the REVIEW convergence gate
(sessions missing only rounds / handoff often have zero commits; ⛔ not to be reported as not converging). "Not pushed" alone ⛔ doesn't override a main-session blocker (a session blocked on main-session prerequisites
naturally didn't push).

## Action

Unpark, reopen, redispatch a dev session with a prompt (`HEAL_PROCESS_PROMPT`) carrying the **previous raw text** (≤ 2000 chars) + each gate's correct path (`PROCESS_HINT`),
⛔ no owner push. For ops items without a separate worktree (`wt=None`), "not pushed" uses `PROCESS_HINT_SHARED_TREE` instead: ⛔ no pull / push by itself
(it would push other items' local commits from the main worktree too); hand to the main session to check. Pushed only on the `PROCESS_REPORT_AT` (3)rd time for the same item; the card only says
"stuck on dev workflow gate «…»" + how many attempts, ⛔ never picking "what you need to do" from the raw text; after reporting the count restarts (another allowance once the owner reopens).

## Notification text (shared with the HUMAN row)

Comma clauses that would be left with holes after masking hashes / paths / codenames / internal terms are dropped whole (`_drop_holed`, giving the period back to the previous segment); the real ask and hard-error clauses
("磁盘空间不足 /var/log/syslog", disk full) are kept in masked form. "What you need to do" only picks clauses recognized by `real_asks`.

## Round count

The root cause of stuck review round counts (after a rebase the machine only counts 2 rounds) and the full review count `runs` are in `dev-review-runs.md`.
