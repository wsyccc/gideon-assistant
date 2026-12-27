# Sending new mail: gmail.send + mail-compose

Alex / Sam tells Elsa in Feishu "send xxx an email with this picture, explaining…" → draft per instruction → confirm card → Alex clicks send → read back from Sent.
Finding people without an address: `gmail-compose.md`; replying in a thread: `gmail-reply.md`. The graph is `mail-compose` (diagram in `gmail-compose.md`), no second one.
Code `services/feishu_bot/mailnew.py` (criteria, drafting), `mailcompose.py` (graph), `src/gideon/connectors/gmail_send.py` (send and read-back).

## Which capability

| Case | Capability |
| --- | --- |
| Same thread, one recipient, images only, Alex's DM | `gmail.send_reply` (as before) |
| New mail, several recipients / cc, file attachments, started by Sam or in a group | `gmail.send` |

`gmail.send` executes only for Alex; a direct call from the chat model is refused by `ConfirmGate` (the flow supplies all arguments).

## What counts

`mailcompose.intent` (named person) as before, plus `mailnew.direct_intent`: the sentence gives an address or says 「发到我(另一个)邮箱」 ("send to my (other) mailbox").
Asking whether it was sent, 「先别发」 (don't send yet) and 「帮我回…」 (reply for me) don't count. Only Alex and Sam can start it (Elsa one-on-one, or @Elsa in a group). This path skips the chat model, so it works when the local model is down.

## Recipients, body, attachments

- Recipients: addresses written in the sentence (next to words like 「发给 / 抄送」 send to / cc, or a reply that is only an address; addresses mentioned in the body don't count); 「我另一个邮箱」 (my other mailbox) comes from the account registry; a named person is looked up with `gmail.search`, unsure → buttons for Alex to pick,
  not found → ask for the address (an address reply resumes drafting). ⛔ No guessing. At most 10 in total; more → nothing is sent, said explicitly.
- The body starts at 「说 / 告诉 / 内容…」 (say / tell / content): a later address counts as recipient only in a separate clause starting with 「抄送 / 发给 / 收件人」; "reply" is also judged only in the instruction part.
  A partly recognized address (`o'connor@`) is reported as is, not sent. Answering a missing-address prompt with 「另给 x 发一封…」 (send x another one) starts a new mail.
- Language: what the instruction says; else English if their past mail is English; else follow the instruction (mail to yourself follows the instruction only). Call site `elsa-mail-new-draft` produces subject and body.
- Attachments: images and files from this message, sent just before, or earlier in the thread (thread ones only when this sentence mentions images / files); stored by content digest, each attached once;
  files keep their names. Kept locally 90 days, then say so and ask to resend. 20MB total.
- Files already attached to another mail in the thread don't follow automatically when there are others. A reply (`gmail.send_reply`) needing files switches to `gmail.send` on the same thread.

## Confirm card

Recipients / cc / subject / full text / attachment previews (thumbnails, file names) + 「确认发送」 (send) 「不发」 (don't). **Send cards don't expire**, button and 「做」 alike; only Alex can click.

Started by Sam or in a group: the card goes to Alex's Elsa DM (saying who wants to send), the original thread gets a status card without buttons, updated with the outcome (waiting / sent / not sent / failed / unknown).
The status card shows no addresses or original subject found in Alex's mailbox (addresses in a new subject / body are replaced too); once Alex edits the draft in DM,
the status card drops subject and body. Only the initiator and Alex can edit; while the original thread has unprocessed messages the button doesn't go through, nor does 「做」.
Two people in one group thread each edit and withdraw only their own; replying 「取消」 to an old status card doesn't touch the current mail. Status cards are rewritten after a restart following a button cancel.
Drafting for someone else doesn't use Alex's old mail; failure details go only to Alex.

## Editing

Reply 「改一下:…」 (change: …) in the card thread (Sam can in their own thread) → new card, old one void. Recipients only from addresses in that sentence; 「去掉附件」「去掉抄送」 (drop attachments / cc) work.
Changing only a name (「改发给 Bob」) voids the old card; reply with an address to continue from the previous version. If recipients or attachments were changed / removed and the new draft fails (or raises), the old card is void too.
「换成 b@」「把 a@ 换成 b@」「去掉抄送 a@ 和 b@」「收件人加上 c@」 edit the list by code; calendar items on the card stay unless he says otherwise.
Replying to an old status card doesn't affect the current mail. An unwritten status card is retried at startup, given up after 3 tries. 「附上刚才那个文件」 attaches the file just sent; not found is written on the card.
A draft started by someone else is voided by 「取消」 from them or Alex in the original thread; replies to the initiator / group carry no addresses from Alex's mailbox.

## Send and read back

Message-ID derives from request_id; Sent is checked before sending; an error after handing to SMTP = unknown, ⛔ no rerun (whole mail rejected at DATA = not sent).
Read-back from Sent checks subject, recipients, cc, body (line by line), thread (new mail must have no In-Reply-To) and each attachment's sha256. Thread headers aren't folded at 78 chars (long Message-IDs would be encoded).
Some addresses rejected: the rest were sent, result unknown listing the rejected ones; the list is persisted so a replay without receipt doesn't report success.

## Off-the-shelf evaluation

- Candidates: ① Gmail API; ② stdlib `smtplib` + `imaplib`, same as `gmail.send_reply`; ③ a CLI (himalaya).
- Maintenance: ② follows Python; ① needs a production OAuth app (rejected earlier); ③ another dependency and account config. License: ② stdlib, free.
- Security: password only via secret table `gmail.app_password`, IMAP read-only + PEEK; drafting masks outbound text, ⛔ no web search.
- Decision: own code reusing connector, confirm card and decision graph, no new dependency.

## Source of truth and periodic checks

Sent or not = Gmail Sent; recipients = the sentence, the account registry, correspondence searched at the time (⛔ no cached address book); pending = `<state dir>/feishu/pending.json`.

## Deriving facts that change

Own mailboxes from `config/actors.toml` (change the registry to switch); others' addresses are searched each time.

## Agent fallback

The model only identifies whom to find and writes subject and body. If down: the name is taken by code; no draft → say nothing was sent; a failed edit keeps the old card (unless recipients changed).

## Change / failure handling

- Unrecognized phrasing falls to normal chat; add it to `SEND_MAIL_RE` / `REVISE_RE` with a test.
- Over 20MB: currently noted on the card as not attached; use a share link if ever needed.

## Tests

`tests/test_gmail_send.py`, `services/feishu_bot/test_mailsend.py`, `test_mailfix.py`, `test_mailcompose.py`; live test: `verified` in `config/capabilities.toml`.
