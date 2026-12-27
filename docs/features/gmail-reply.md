+++
id = "gmail-reply"
title = "Gmail reply (gmail.send_reply)"
summary = "Elsa drafts an English reply → sent only after Alex reviews the full text and confirms: SMTP from alex@example.com to one recipient in the original thread; the request_id fixes the Message-ID to prevent double sends; Sent is read back over read-only IMAP."
expert = "gideon-dev"
paths = ["src/gideon/connectors/gmail.py"]
design = ["docs/design/gmail-reply.md", "docs/design/gmail-reply-thread.md", "docs/design/gmail-self.md"]
tests = ["tests/test_gmail_reply.py", "services/feishu_bot/test_gmail_confirm.py", "tests/test_gmail_thread.py", "services/feishu_bot/test_mailreply.py"]
+++
- Alex only (`ctx.actor`); from a model entry it runs only under an executor with `holds_writes` (ConfirmGate) (`gateway.agent.OWNER_CONFIRM_CAPS`).
- One recipient; with in_reply_to the recipient must be in the original thread; subject only = new mail, no threading; no prior mail and no subject = not sent.
- Message-ID derives from request_id, Sent is checked before sending; an error after hand-off = unknown, ⛔ no retry. Message-ID search results are verified for exact equality (IMAP HEADER is a substring match).
- IMAP is always readonly + PEEK; the password comes only from secret `gmail.app_password`.
- Before Feishu parks it, `pin_thread` pins the target mail (`bot.PIN_HOOKS`); not pinnable = not parked; FROM substring hits are verified by full address.
- The confirmation echo / card shows `body` / `to` / `subject` in full as plain text (`cardconfirm.FULL_ARGS` / `VERBATIM_ARGS`).
- Read-only `gmail.read_thread`: reads the whole Gmail thread by Message-ID / sender (X-GM-THRID, including Alex's sent mail) + his past replies to this person from Sent (TO substring hits verified); Alex only. The target never moves past the anchor; target not fully read = `complete=false`.
- Replying from a thread (`services/feishu_bot/mailreply.py`): code detects "reply for me / pick X", takes the original from `notify_ctx.mail`, pre-reads the thread into the prompt; recipient / target are pinned by code (`ConfirmGate.fill`); no draft → bounce once, then code states the facts; ⛔ never ask for the address / vaguely claim Gmail is not connected.
- Sending new mail on the owner's behalf (attachments, address in a body, `contact=`): cards `gmail-compose`, `gmail-send`.
