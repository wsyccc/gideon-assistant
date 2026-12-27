+++
id = "gmail-compose"
title = "Send mail: find the recipient first (gmail.search + graph mail-compose)"
summary = "\"Send an email on the X mail\": search Gmail for the thread and address (noreply notices: the one written in the body), attach images, confirm card / buttons; sending still via gmail.send_reply confirm."
expert = "gideon-dev"
paths = ["src/gideon/connectors/gmail_find.py", "src/gideon/gateway/mailguard.py"]
design = ["docs/design/gmail-compose.md", "docs/design/gmail-compose-search.md"]
tests = ["tests/test_gmail_find.py", "tests/test_gmail_content_search.py", "services/feishu_bot/test_mailcompose.py", "services/feishu_bot/test_mailfind.py"]
+++
- Alex only; this flow ⛔ sends no mail; sending only via `gmail.send_reply` (confirm card / reply 「做」, do), attachments compared by Sent read-back.
- Intent, finding the target, choosing recipients and which images are all code; the model only picks search terms and writes the English body.
- Attachment name = `<sha256>.<ext>`, only code can fill it; only noreply notices reply to an address written in the body.
- Finding old mail by content (`mails`), addresses only from sources, found answers must not be swallowed by confirm wording: `gmail-compose-search.md`. The model ⛔ doesn't search in groups.
