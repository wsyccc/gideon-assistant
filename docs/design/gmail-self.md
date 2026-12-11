# Mail watcher: self-sent mail / skip calendar question when already booked / sender line from one header

Belongs to feature cards `gmail-watch` and `convo-cal`; this is step 10 of the `gmail-watch.md` flow (split out
because that page is at the 8000-byte limit).

## Why
A `gmail.send_reply` self-test sent a mail to Alex's own address (From = To, In-Reply-To pointing at the teacher's
mail). Self-sent mail appears in both folders, so gmail-watch treated it as new and pushed a course card ("Mia
makeup lesson confirmed") to the courses group. The card's sender read "Jamie <alex@example.com>" (name from the
model's org, address from the From header), and it asked whether to add a calendar event that convo-cal had already
written.

## gmail-watch (`services/gmail_watch/watch.py`)
1. **From is one of our own addresses** (`imapfetch.USER` + the same owner's other addresses in
   `config/actors.toml [[account]]`, case-insensitive; see `identity-accounts.md`) → `skipped_self`: checked first
   right after trade recording; no model call, no push, no Sent-correspondence lookup (not added to `known`), marked
   seen. Alex's replies / mail to himself / Gideon self-tests all go here ⇒ a `gmail.send_reply` self-test never
   reaches Alex / a group, with no pre-registration or dry-run. Correspondence with the other party (what Alex
   replied, whether it was settled) is convo-cal's job, which reads the whole thread.
2. **Before suggesting "add to the family calendar", read the calendar** (`cal_lookup` → executor read-only
   `calendar.events`, family, that day):
   - "Already there" = same day + same start time + (a shared title word: English whole word ≥3 letters, Chinese
     2-char fragment, excluding "mia"; or one of the convo-cal contact's `keywords` appearing in both the suggested
     title and the event). No start time = not sure, ask as usual; `gideon-schoolday-*` does not count.
   - Hit → the calendar line says the event already exists and nothing needs adding; to-dos about writing / adding
     that day (or with no date) to the calendar are removed; other dates / years and delete / cancel / change items
     stay.
   - Calendar unreadable → ask as usual (prefer asking). Sender is a registered convo-cal contact and nothing was
     found → add a note that reschedule threads are tracked by the conversation calendar and written once settled.
   - Only affects suggestions; create goes through `calendar.create_event`, which dedups inside the capability.
3. **The "from" line** uses only the display name + address from the same From header (`来自:name <addr>`, "from: …"); the
   model's org is written separately as "(org: …)". ⛔ Never pair the org with the From address.
   `mailreply.ADDR_IN_BODY` still recognizes old cards by `<addr>`.
4. **Recipient by account** (rules in `identity-accounts.md`): mail sent to Alex's mailbox is for Alex. The prompt
   gets an `identity.owner_line`; after the model returns, `owner_fix` replaces the registered name the mail **uses
   to address the recipient** (the display name of our address in To / a salutation like "Hello Sam Lee,") with
   Alex as a whole word in title / summary / key / todo (calendar fields untouched: calendar writes are keyed by
   title, and an inconsistent rename across model retries would create a duplicate). Example fixed: an e-signature
   request pushed as "Sam Lee needs to sign". A body that merely mentions Sam Lee (not addressing the recipient) is
   not changed and no owner line is added. The salutation is only searched at the start of the body (subject not
   included); other From / To addresses are passed in to judge same-name cases; our address only in Cc (not To) does
   not count. Owners come from `config.load_people`. `imapfetch.parse_headers` provides `to_named` (display name +
   address of each To entry) for this.

## convo-cal (`services/convo_cal/watch.py::to_self_only`)
Mail from self to self (From and all To + Cc + Bcc are ours; Bcc only exists in our own sent copy) is removed from
the thread, ⛔ never counted as "our side confirmed"; removal happens before taking the latest `max_messages` (self
tests do not use up slots); mail whose recipient headers cannot be read is kept. `imapfetch.HEADERS` gained CC / BCC.

## Off-the-shelf evaluation
- Options: ① a Gmail filter (from:me auto-archive / skip inbox); ② decide by From in gmail-watch; ③ make the
  send_reply self-test a dry-run.
- ① is configured by hand in the Gmail UI (not in the repo, lost on account change) and writes mailbox settings;
  ③ loses the value of a real send + read-back. No third-party dependency in any option.
- Decision: ② a few lines of code (reusing `imapfetch.USER`); the calendar lookup reuses the read-only executor
  capability `calendar.events`.

## Source of truth / periodic checks
- Our addresses = `imapfetch.USER` + the owner's addresses in `config/actors.toml [[account]]` (owner gideon-dev);
  truth for "already there" = the family calendar itself (read fresh each time, not cached).
- Watch the `skipped_self` count in gmail-watch logs; add new personal addresses to `[[account]]`.

## Facts that change
- "Already there" reads that day's calendar per mail, no state; if the event was deleted, the next mail asks again.
  Times use the `calendar.events` start offset as-is, consistent with convo-cal.

## Agent fallback
- Pure code; no agent call. No valid date / start time from the model → no lookup, ask as usual.

## What may change / failure handling
- False "already there": the card names the existing event, so Alex sees it at a glance. Calendar read failure →
  ask as usual. Alex changes primary mailbox → update `imapfetch.USER`.

## Known gaps
Same day + same time + one shared word may still match a different class with a similar name; "2027年 12/6" only
yields month-day.

## Verification
Real IMAP fetch of the self-test mail and the teacher's mail through the new `handle_one` (real model, real family
calendar read, push / calendar replaced by recorders): self-test → `skipped_self`, 0 model calls; teacher mail →
"来自:Jamie Lee <teacher.jamie@example.org>(机构:…)" ("from: … (org: …)"); the existing piano makeup lesson was recognized by
`cal_already`.

## PayPower routine-transaction muting

PayPower "debit $1,000" / "credit $500" are normal payments / top-ups and are not pushed; any other PayPower mail is
pushed (even if the model says quiet / ad), judged only by direction + amount. `paypower.py::routine_hit` runs after
the mute list; a hit → `skipped_mute`. The rules (pinned template, both amounts must agree, balance line ignored,
negation / reversal words / truncation / multiple transactions still push) are in the module docstring; the amount
table is `[paypower].routine`. The $1.95 fee accompanying each $1,000 debit is still pushed.
