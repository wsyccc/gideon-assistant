# Finding the recipient before sending mail for the owner: gmail.search + mail-compose

Sending itself (confirm gate, idempotency, read-back) is in `gmail-reply.md`; replying to the mail of a notification thread in `gmail-reply-thread.md`. This page covers **a named person with no address given**.
Code `services/feishu_bot/mailcompose.py`, `src/gideon/connectors/gmail_find.py`, `gmail.py` (attachments, contact addresses in bodies).

## Why

"Send the property management a mail about the bedroom ceiling peeling" plus two photos: Elsa only drafted English text and stopped (she could only reply to the mail of the thread, couldn't search, couldn't attach photos).
The mail to pick up had been sent by a noreply address, with the body naming `pm@strata.example` as the contact.

## Which messages take this path

`mailcompose.intent` (code): a named 「给 X 发 / 回邮件」 (send / reply mail to X), 「给 X 那个邮件发…」, 「发邮件给 X」, 「回一下 X 那封邮件」, and English `email X` / `send an email to`.
Status questions (「发了吗」「有没有邮件」), negations (「先别发」「我自己发」) and an unnamed 「帮我回邮件」 don't count.
An address in the message / mail to yourself, several recipients, new mail, messages from Sam: `gmail-send.md`.
In a notification thread 「帮我回」 (reply for me) replies as before; **exception**: the notification's sender takes no mail (noreply), so a reply would reach nobody and this flow is used (the sender domain is a search term and that mail is included);
naming someone other than the notification's sender (compared by sender name and address only, ⛔ not the subject) also takes this flow, without including that notification. A full address given in a notification thread is still drafted
in the conversation. Sender takes no mail, or the message says 「发给 <别的邮箱>」 (send to another address) → ⛔ don't pin the recipient back to the notification's sender. If the same message also asks for a calendar change, this flow only sends the mail and says the calendar was not done.

## Follow-ups in the same thread and fallback

A follow-up such as "search again… which address, and draft what you'd send" once fell into the normal conversation, and the card attached there had no photos and no thread. Two code checks:
- **Rerouting follow-ups** (`topic_request` + `follow_up`): the thread was opened by a send request from Alex and the mail has not gone out → "find which mail / want the draft / photos missing / resend"
  takes this flow with the original words and photos (if the case was not recorded, the thread's first message is read), voiding the old send card first. With a card / candidates still pending only 「重新找」 (search again) counts.
  Confirm / cancel words, 「先别发」 (don't send yet) and messages with an address are not rerouted.
- **Fallback** (`ensure_images`): when the conversation is about to attach a send card, photos of this message / thread are attached automatically, no card if they can't all be fetched; in a send thread a card without the original mail thread is rerouted to this flow.

## Flow

<!-- flowgraph:mail-compose -->
```mermaid
graph TD
    START --> parse
    again --> wait
    draft --> END
    execute -.->|done| finish
    execute -.->|retry| again
    execute -.->|unknown| finish
    finish --> END
    mark --> execute
    parse -.->|direct| draft
    parse -.->|go| search
    parse -.->|stop| END
    recheck -.->|changed| finish
    recheck -.->|closed| finish
    recheck -.->|go| mark
    recheck -.->|unreadable| again
    record --> send
    search -.->|many| record
    search -.->|one| draft
    search -.->|stop| END
    send -.-> wait
    send -.->|rejected| END
    wait --> recheck
```

- **Photos**: those on this message + sent separately before, stored at `<state dir>/mail_attach/<sha256>.<ext>` (cleared after 90 days); the number not fetched / over limit (10 photos, 20MB) is stated on the card.
  Photos sent straight in chat count for 3 minutes and only for a case started directly; 10 minutes within the same thread; **never carried from another thread**; no draft / "none of them" returns the photos to the original thread.
- **parse**: the model reads only this sentence and gives search terms (the person's name, English keywords of the matter); English names in the original words are merged in by code; with a proper name present, generic terms like property management are dropped
  (they once dug up a mortgage mail); model down → the names code extracts.
- **search**: read-only `gmail.search` (below) + old mail notifications mentioning the name (Message-ID as `hint_ids`).
- **one / many**: confident → draft a confirm card directly; otherwise send a 「这封信发给哪个?」 (which one gets this mail?) card with one button per candidate + 「都不是」 (none of them) (the generic decision node, button `mailpick`).
  Draft failure = no mail sent, the card becomes clickable again. A click queues behind unprocessed messages of the thread; a correction arriving mid-draft means the old draft is not attached.
  Which photos the case carries is recorded before fetching them: a restart replays and continues.
  "This case has attached a card" is recorded before attaching: after a crash the continuation does not redraft (redraft = new request id, the same mail could go out twice).
- **draft**: read the original mail (`gmail.read_thread`) + letters Alex wrote to them before → the runner returns only the English body (call site `elsa-mail-draft`) →
  `ConfirmGate` holds it (recipient / thread replied to / attachments pinned by code) → the confirm card states recipient, thread, photo count and the full body.
- **After confirmation**: `gmail.send_reply` (or `gmail.send`, split in `gmail-send.md`), read back from Sent, attachments compared one by one by sha256. ⛔ Nothing is sent without confirmation.
- **Adding photos**: photos sent after the card is up (same time limits) → merged into **this case's mail** (recipient, thread and original attachments line up) with a new card; not if the old card was just clicked; while still choosing a recipient they are carried along.
  Photos sent straight in chat only merge into a case started directly. "Which photos to switch to" is recorded before swapping cards, so a restart replay tells old from new.
- **Voiding**: redirecting in the thread to another address / person voids the old card first, even if the new draft can't be attached; another mail attached in the thread voids the old picker buttons. With incomplete photos the mail is not attached,
  nor is the calendar action that follows it. A picker card too old with photos already cleared → say so, ⛔ no draft.
- **Button clicks**: if reading the decision store takes over 2 s, reply first and judge in the background; if new words arrive in the thread meanwhile, this click yields.
- **Editing the draft**: 「改短一点」 (shorter) in the thread → the same graph goes the `direct` edge straight to draft and the new card replaces the old (rules in `gmail-send.md`);
  an edit not recognized as such that lands in the conversation and attaches a send card again still has recipient / thread / attachments pinned by `pinned_from`.

## gmail.search criteria

How recipients are found, who counts as a contact, and sending to an address written in a body → `gmail-compose-search.md`.

## Existing options evaluated

- Candidates: (1) Gmail API; (2) stdlib `imaplib` (X-GM-RAW) + `smtplib` attachments; (3) an existing CLI (himalaya, MIT).
- Maintenance: (2) ships with Python and matches the existing sending; (1) needs a published OAuth app (already dropped); (3) one more dependency and config. No fees.
- Security: reuses the secret table's `gmail.app_password`, IMAP readonly + PEEK, photos stay local; mail text to models is redacted as for drafting, ⛔ never in the web-search tier.
- Decision: our own, reusing the connector, decision node and confirm card, no new dependency.

## Source of truth and periodic checks

- Correspondence and addresses = Gmail (searched each time, ⛔ no cached address book); whether it was sent = Sent; decision state = PG `mail-compose:<case id>`.
- `<state dir>/feishu/mail_compose.json` only records recent separately-sent photos and each thread's case; `mail_attach/` accumulates photos, clean when large.

## How changing facts are derived

A new property manager: the contact address is taken from the current notification text each time, several are listed as buttons for Alex.

## Agent fallback

The model only reads search terms and writes the body, everything else is code. All models down: search terms are the names code extracts, and if no draft can be made it says honestly that nothing was sent.

## What may change / what to do on errors

- Unrecognized phrasing: falls into the normal conversation (which also has `gmail.search` and the fallback gate); add it to `INTENT_RES` / `FOLLOW_RE` with a case.
- A Chinese form of address can't be searched: reply 「缺收件邮箱」 (recipient address missing); give the address once.

## Tests / measurement

`tests/test_gmail_find.py`, `services/feishu_bot/test_mailcompose.py`; live tests are recorded in progress.md.
