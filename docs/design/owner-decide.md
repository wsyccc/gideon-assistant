# Decision cards notify.owner_decide

Split from `owner-dm.md` (entry, dedup, options there). Status: enabled.

```
~/Personal/Gideon/bin/gideon-owner-dm decide --backlog bl-xxxxxxxx --source dev-harness --title '…' [--on-do queue|note] < body.md   # server only
~/Personal/Gideon/bin/gideon-owner-dm status --ask od-xxxxxxxxxx      # state: pending / claimed / pushing / done / unknown, choice: do / skip
```

The subject is always one **Gideon backlog item** (upgrades belong to Gideon): the caller files it with `gideon-dev backlog add`
(not auto), then sends the card. "做" (do) = executor `queue.add` (`only_open`: open rechecked inside the queue lock, order.txt
read back); "不做" (skip) = a `backlog.note`, no dispatch; with `on_do=note`, "do" only records a note too. ⛔ "Run the caller's
command on tap" is not supported (the button lives in public Lark; running arbitrary commands on callback hands over a shell).

**A LangGraph flow**: this flow's check node (params / item exists / `on_do=queue` takes only open and not risky, `note` takes
open / blocked / body over `BODY_MAX` or a line over `LINE_MAX` refused, ⛔ not truncated / dry-run in dev sessions, computes the
item version) feeds the **generic decision node** (send card → interrupt and wait → claim → reread → execute → update card),
thread `owner-decide:<id>` in the NAS PG. Claims, rounds, versions, back to pending on failure, unknown ⛔ not allowed again,
resume after a process death: `decide-graph.md` (diagram there). Replaying a request_id whose thread exists while the graph did
not complete (flow changed / lock lost / DB down) → RemoteOutcomeUnknown (the card may already be out, ⛔ never report "not
sent" and have the executor resend under a new id). If on "do" the item version (title / kind / expert / acceptance / notes)
differs from when the card was sent → not executed, the card says it is void, resend; not open → not queued, the card says so.
Only Alex is accepted. Chunks split across a code fence are closed with the same fence. Cards from the old format
(owner_decide.json) reply 「旧拍板卡已失效,请重发」 (old decision card void, please resend). Button callbacks enter the system bot's
long connection on server (`bot.handle_card_action` → `ownerdecide.handle_action`, no thread barrier).
