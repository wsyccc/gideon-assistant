+++
id = "gmail-send"
title = "Sending new mail (gmail.send + graph mail-compose)"
summary = "Alex / Sam ask Elsa to send mail: draft per instruction (several to / cc, Chinese or English, image and file attachments) → a non-expiring confirm card only Alex can click → read back from Sent."
expert = "gideon-dev"
paths = ["src/gideon/connectors/gmail_send.py"]
design = ["docs/design/gmail-send.md"]
tests = ["tests/test_gmail_send.py", "services/feishu_bot/test_mailsend.py", "services/feishu_bot/test_mailfix.py"]
+++
- Only Alex can click / execute; the chat model ⛔ never calls `gmail.send` directly (the flow supplies all arguments, `ConfirmGate.fill`).
- The model ⛔ doesn't pick recipients: written in the sentence, in the account registry, confirmed by `gmail.search` or picked by Alex. Changing recipients always voids the old card.
- Send cards don't expire (`cardconfirm.ttl_for` / `bot.text_ttl`); initiator not Alex's DM → card to Alex's DM, the original thread gets a button-less status card.
- Drafting for someone else ⛔ doesn't read Alex's old mail; failure details go only to Alex.
- Read back from Sent: success only if subject, recipients, cc and attachment sha256 all match; unknown ⛔ never resent.
