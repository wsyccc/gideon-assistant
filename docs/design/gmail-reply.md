# Gmail reply: gmail.send_reply

Requirement: Elsa tells Alex about an important mail in Chinese → he states his intent in the thread ("agree to this
time, draft me a reply") → Elsa drafts an English reply for him to review → it is sent only after he answers "do it"
/ presses "✅ confirm". ⛔ Never sent without confirmation, never automatically, never in bulk. Code:
`src/gideon/connectors/gmail.py`.

## Flow

1. Elsa (Feishu thread, `services/feishu_bot/bot.py`) calls `gmail.send_reply(to, body[, subject, in_reply_to])` as
   Alex asks. The gmail domain in `config/toolpick.toml` (mail / reply / email …) makes the tool available.
2. Before `ConfirmGate` parks the call it runs `bot.PIN_HOOKS["gmail.send_reply"]` = `gmail.pin_thread`: a read-only
   IMAP lookup **pins** the mail being answered (fills `in_reply_to` + `Re: <original subject>`). If it cannot be
   pinned (no incoming mail and no subject / Gmail unreadable / recipient not in the thread) → not parked; Elsa tells
   Alex why. So what Alex confirms is exactly what is sent, even if new mail arrives meanwhile.
   It is then parked as "pending confirmation", echoed by code: **the full `body` with line breaks**; `to` /
   `subject` / `in_reply_to` are not truncated either and are shown verbatim as `plain_text`, not rendered as
   Markdown (`cardconfirm.FULL_ARGS` / `VERBATIM_ARGS`; other capabilities' args remain lark_md truncated at 120
   chars). To revise, Alex just says it again; the new proposal replaces the old one.
3. Alex replies with a confirm word / presses the button → executor `gmail.send_reply`; request_id derives from the
   source message + args (`bot.request_id_for`).
4. Handler:
   - **Alex only**: `ctx.actor != "alex"` → failed (Sam saying "do it" does not send).
   - **One recipient**: `to` must be a single address (registered pattern + code check); ⛔ no Cc / Bcc / multiple.
   - **Threading**: with `in_reply_to` → find the original in All Mail by Message-ID; `to` must be in its From /
     Reply-To / To / Cc. With neither (only a direct `bin/gideon run`; the Feishu path is pinned) → reply to the most
     recent mail in All Mail whose sender is **exactly** this address (IMAP FROM is a substring match, `alice@` hits
     `malice@`; each candidate's full address is verified, up to 100 back; if none matches, say "not found in the
     last 100" and ask for in_reply_to, ⛔ never "no mail from them") with `Re: subject`, In-Reply-To, References;
     none at all = not sent. `subject` without `in_reply_to` = an explicit new mail (recipient given by Alex), no
     threading.
   - **No double send**: Message-ID = `<gideon.<sha256(request_id)[:24]>@gmail.com>`; check Sent for it before
     sending; present → not sent again, result `already_sent`.
   - SMTP `smtp.gmail.com:465` as `alex@example.com`; the password reaches memory only from secret `gmail.app_password`
     (⛔ never in logs / argv / receipts / exceptions).
5. Verify: open `[Gmail]/Sent Mail` **readonly**, find by Message-ID (HEADER search, then Gmail
   `X-GM-RAW rfc822msgid:`), up to 6 × 5 s; succeeded only if found with matching recipient; the receipt carries
   `sent_uid` / `message_id` / `subject`.
   - **Message-ID lookups always require exact equality** (`_find_msgid`, shared by original lookup / pre-send Sent
     check / read-back): IMAP `HEADER` search is a substring match, so another mail whose header **contains** the
     target would hit (wrong thread, a false "already sent", read-back accepting an impostor). Each hit's headers are
     fetched and kept only if the Message-ID is the target (only whitespace / RFC comments around it, scanned
     linearly; a header over 998 chars = undecidable; parentheses in a domain literal are not comments), checking at
     most the newest 100. Header read failure / FETCH without header data / over 100 hits unresolved = undecidable
     (raises: before sending → failed, not sent; read-back → unknown); ⛔ never treated as "not found" (that would let
     the pre-send check pass and double-send). X-GM-RAW counts as not found only if the command itself is unsupported.

## Replying from a thread

"Reply for me / pick X" → code fetches the original, pre-reads the thread and pins the recipient; see
`gmail-reply-thread.md`.

## Failure semantics

| Step | Result | Retry? |
| --- | --- | --- |
| Not Alex / bad args / password unreadable / IMAP unreachable or login rejected / original not found / recipient not in thread | failed (not sent) | yes |
| SMTP unreachable / login failed / recipient or sender refused (`SMTPRecipientsRefused` / `SMTPSenderRefused`) | failed (not sent) | yes |
| Disconnect during delivery, DATA rejected, other exceptions | unknown | ⛔ no; check Sent first |
| Handed off but not readable in Sent / recipient mismatch | unknown | ⛔ no |

Replaying the same request_id → the executor returns the previous receipt (running is recorded before the side
effect, so a crash replay only says "in progress", ⛔ never resends); if the receipt DB is lost entirely, the pre-send
Sent check blocks it. Known edge: losing the DB and retrying within Gmail's few-second Sent delay defeats the second
line (the receipt is the primary defense).

Limits: body ≤ 1500 chars, subject ≤ 200 — the body limit follows the Feishu text echo `bot.MAX_ECHO` (2500) so the
longest valid draft can always be echoed in full (locked by `test_longest_allowed_draft_still_fits_echo`). IMAP
login failure closes the socket.

## Gate: no confirmation step in the model entry → rejected

`gateway.agent.OWNER_CONFIRM_CAPS = {"gmail.send_reply"}`: if the model picks this tool and the executor lacks
`holds_writes = True` (only `ConfirmGate` has it) → rejected, ⛔ not executed. So `bin/gideon ask "reply to the piano
teacher…"` cannot send (model-drafted, nobody reviews it); the Feishu thread can (parked until Alex confirms).
`bin/gideon run gmail.send_reply to=… body=… --request-id …` is Alex giving full args in a terminal, without a
model, and still works. The public MCP entry (`mcpgw/tools.py`) is an allowlist that excludes this capability.

## Off-the-shelf evaluation

- Gmail API `users.messages.send` needs a verified OAuth app (rejected for gmail-watch); `yagmail` / `himalaya`
  wrap smtplib, add a dependency and hand the password to a third-party library.
- Decision: stdlib `smtplib` + `imaplib`, reusing the existing `gmail.app_password` (no new credential, no
  third-party egress, IMAP read-only).

## Source of truth / periodic checks

- Truth for "was it sent" = Gmail Sent (read back by Message-ID); executor receipts are only records.
- Account and password: `alex@example.com` + secret `gmail.app_password` (shared with gmail-watch); gmail-watch
  sends the ops reminder on login rejection.

## Facts that change

- Recipient / thread are never remembered by the model: without a Message-ID, look up the latest mail each time;
  the subject derives from the original (no extra "Re:").

## Agent fallback

- The model only drafts the body and fills the recipient; whether to send is decided by code (ConfirmGate + actor
  check + OWNER_CONFIRM_CAPS). Model unavailable = no draft = nothing sent; Alex can run
  `bin/gideon run gmail.send_reply …` himself.

## What may change / failure handling

- Gmail rewrites the Message-ID so read-back fails → receipt unknown, ⛔ do not resend; check Sent in Gmail web, then
  adjust `_find_msgid`.
- Password changed / app password deleted → failed "login rejected"; re-run `secret put gmail.app_password` per the
  gmail-watch reminder.
- Attachments / Cc / multiple recipients → change this doc and the code checks first; ⛔ do not just relax the pattern.

## Tests

- `tests/test_gmail_reply.py` (fake IMAP / SMTP sharing one fake mailbox),
  `tests/test_gateway.py::test_owner_confirm_caps_rejected_without_confirm_gate`,
  `services/feishu_bot/test_gmail_confirm.py`.
