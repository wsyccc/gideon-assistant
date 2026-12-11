# Klasso teacher reply: school.klasso_reply

Motivation: Elsa drafted a reply to a teacher and offered "say send and I'll send it", but the capability table only had the read-only `school.klasso_search` — a promise it could not keep.
Goal: Elsa drafts -> the owner says "send" -> the reply goes out in **the Klasso conversation that triggered the notification** and is read back. ⛔ Never send unconfirmed, never auto-send, owner only.
Code: `src/gideon/connectors/klasso_reply.py` (send / read back), `services/feishu_bot/klassoreply.py` (pins the conversation in the thread), `services/klasso_watch/watch.py::reply_target` (records the conversation on push).

## Flow

1. When klasso-watch pushes a conversation message it records `{conv_id, teacher, teacher_id}` (conversation id from the API + sender of the last new message) into `notify_ctx` via the `klasso` argument of `notify.owner_push`
   (`notifyfeishu.parse_klasso` accepts only `conv.…` / `person.<uuid>` shapes). Feed / notification / web-fallback (hash id) pushes record nothing.
2. The owner says "reply to the teacher…" in that notification's thread -> Elsa writes the text (between `---` lines, rule 9) and calls `school__klasso_reply` (body only).
   `ConfirmGate` overrides conv_id / teacher / teacher_id with `klassoreply.target(notify_ctx)` **before arg pre-checks** (whatever the model filled in is replaced).
   If the thread root is not a Klasso conversation notification = no pending action; reply with `klassoreply.REFUSE`: ask the owner to send in Klasso and give copyable text, ⛔ never "say send and I'll send it".
   `PIN_HOOKS` only checks argument format (⛔ no browser connection while pending). The card shows the full body and the teacher as plain text (`cardconfirm`).
3. The owner replies "do it" / presses confirm -> the executor runs the handler with request_id = source message + args (`bot.request_id_for`); one plain-language line back in the thread (`klassoreply.sent_line`).
4. Handler (all before clicking Send; any error = failed, nothing sent):
   - Owner only (`ctx.actor`); a "do it" from the spouse does not send.
   - Via `cdp.tunnel(friday)` + `cdp.owned_tab`, open its own tab at `app.klasso.example/c/<conv_id>` and **read-only intercept** the page's own ss2_gql:
     `conversation` (members / `permissions.canReply` / messages), `person` (the one with `canInitiateConversations` = me), `conversationsSearch` (conversation list).
   - **Send to that one teacher only**: if the trigger conversation is one-to-one (members exactly {me, teacher}) send there; a pinned teacher must be a member.
     A pinned teacher_id equal to me -> failed (the confirm card names the pinned person; ⛔ never silently swap recipients).
     Only a teacher name pinned, no teacher_id: infer from the conversation (announcement = creator); inferred name ≠ pinned name -> failed.
   - **Announcement** (canReply=false; Klasso only allows "Privately reply") / **group chat** (⛔ never post into the group: the card only names the teacher, other parents / teachers would see it):
     send only into the **existing one-to-one conversation** with that teacher (2 members in the list, teacher is initiator or owner, opened and verified members exactly {me, teacher}); none / teacher not identifiable in a group -> failed,
     ask the owner to use Privately reply (⛔ never create a conversation on their behalf).
   - Duplicate check: within 24 hours, after the teacher's latest message (later of trigger and target conversation), I already sent the same text in the target conversation = `already_sent`, not sent again
     (backup if the receipt is lost). Cost: deliberately repeating identical text within 24h is skipped (the result says so).
   - "Outcome unknown" marker (`pending_*`): written before Send, deleted after read-back; a marker for the same conversation + text within 24h -> failed, ask the owner to check Klasso. Rules in `klasso-reply-marker.md`.
   - One-to-one: the input box aria-label "Send a message to <teacher>…" must contain the teacher name; no input box = failed.
   - Input box already holds a **different** draft -> failed, ⛔ do not clear it (it cannot be recovered); exactly this text (leftover from last time) -> reuse without clearing or retyping;
     only failure paths where this attempt actually typed (`Browser.typed`) clear the box; rehearsal likewise.
   - Typing: clear first (`innerHTML=''` + input event, then poll until the localStorage draft is saved empty), `Input.insertText` line by line with `execCommand('insertLineBreak')` between lines
     (⛔ no Enter key, it may send). Click Send only if the box reads back = text and Send is enabled; else clear and fail.
   - Any exception after clicking Send = unknown (recorded by the executor, ⛔ never re-run).
5. verify: open a new tab on the conversation and read the API: **my latest message not present before sending (outside `before_ids`) = the text** (`text_key`: whitespace collapsed per line, blank lines dropped, but line breaks must match; rich text treats `<br>` / paragraphs as line breaks) and its send time is not earlier than `SENT_SLACK` seconds before clicking Send (already_sent accepts the message it found).
   Up to `READBACK_TRIES` attempts × `READBACK_WAIT` seconds; mismatch = unknown, evidence includes my latest message.

## Failure semantics

| Step | Result | Retry? |
| --- | --- | --- |
| Not the owner / bad args / cannot reach friday / conversation or self not read / teacher not a member / no one-to-one conversation for an announcement / no input box / wrong recipient in input box / input read-back mismatch | failed (not sent) | yes |
| Error while or after clicking Send | unknown | ⛔ do not re-run; check Klasso first |
| Send clicked, my latest message is not the text | unknown | ⛔ do not re-run |

Same request_id -> previous receipt; receipt store lost -> duplicate check (24h); new request_id after unknown -> outcome-unknown marker.

## Gate: model entry points without a confirmation step are rejected

`gateway.agent.OWNER_CONFIRM_CAPS` includes this capability: an executor without `holds_writes` (only Feishu `ConfirmGate` has it) -> rejected. `bin/gideon ask` cannot send;
`bin/gideon run school.klasso_reply conv_id=… body=… --request-id …` in a terminal (all args explicit) still works. Not on the public MCP allowlist.

## Existing-solution review

- ① official API: none for parents. ② call the site's ss2_gql send mutation: undocumented, changes with releases, needs cookies (⛔).
  ③ drive the input box in the logged-in browser on friday + read back via read-only interception (the CDP approach of klasso-watch / school_search): testid changes fail before sending, never mis-send; stdlib `cdp.py`, no new dependency; no cookie reads.
- Decision: ③; browser call site registered in `config/browser_uses.toml` (`klasso-reply`).

## Source of truth and cadence

- Whether it was sent: the Klasso conversation itself (my latest message in the API); executor receipts are only records.
- Which conversation to reply in: the `klasso` field of `notify_ctx.json` (written by klasso-watch on push); ⛔ never trust the model or guess from the body.

## Deriving facts that change

"Me", teacher, can-reply and the one-to-one conversation are read fresh from the API each time, never cached.

## Agent fallback

The model only writes the body; whether and where to send is decided by code. Model unavailable = no draft = nothing sent.

## What may change / what to do when it breaks

- Changed input / Send testids -> fails before sending; update `INPUT` / `SEND` and `rehearse` first. A changed draft key (`messaging:draftText:<me>:<conversation>`) only affects the post-clear wait.

## Verification / debugging

- Rehearsal (⛔ no Send click): `PYTHONPATH=src bin/gideon-python -m gideon.connectors.klasso_reply rehearse <conv_id> '<text>'`.
- Read-only read-back check: `… readback <conv_id> <my message_id> '<text>'`.
