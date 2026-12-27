# gmail.search rules and contact addresses in the body

Flow overview: `gmail-compose.md`. Code `src/gideon/connectors/gmail_find.py`, `gmail.py`.

## gmail.search rules

1. X-GM-RAW on All Mail: (name) (topic keywords) once, name only once, newest 30 each; mails recorded by notifications are added.
2. Recipient: a real person → them (Reply-To if present); Alex's own mail → its recipient; noreply / system address → the
   contact address written in the body (max 3 per mail). Bulk mail with an unsubscribe header does not count unless Alex has
   written to it. Alex's own addresses never count; image names like `x@2x.png`, quoted old mail, footer unsubscribe / privacy
   boxes, truncated addresses and addresses the send gate rejects are not contacts. A body address must look like a contact:
   same organisation as the sender, or introduced as one (contact / email / 联系…); after "this mail was sent to" / "account
   email" it does not count. Plain text and HTML (with `mailto:` targets) are read, quote blocks such as `gmail_quote` not.
   For Alex's mail to several people: the named one, else list all.
3. Score: topic keywords in the subject weigh most, then the other party's name / mentioned by the notification / Alex wrote to
   them. Certain = only one; or only the first's subject is about it; or the first relates, the second does not and the gap is
   ≥5. A wrong pick is still stopped by the confirm card (which shows recipient and thread).
   Among mails of one address, continue the one **about the matter** (score only ranks addresses). Senders whose name appears only
   in the body get a button; the one whose subject is about it is never pushed off the buttons. A notification with an
   unsubscribe header and no past contact → buttons only, ⛔ never auto-picked.
4. Results carry no old bodies. Tone is read at drafting time only for the chosen one
   (`gmail.read_thread contact=recipient`): mails Alex wrote to them (To / CC); if none and the address came from an
   organisation's no-reply notice (same domain as sender), mails Alex wrote to that domain — which brings facts such as a unit
   number.
5. No sendable address → `nearest` (closest mail); Elsa says the recipient address is missing and shows that mail.

## Sending to an address written in the body

`gmail.send_reply` otherwise requires the recipient to be in the original headers. Also allowed: an address **written verbatim
in the original body**, when the original sender is no-reply or shares its domain (`_listed_contact`). Thread headers
(In-Reply-To / References / Re: subject) still follow the original, so Gmail groups them. `attachments` accepts only system
generated `<sha256>.<ext>` (⛔ paths); model-provided ones are dropped.

## Finding old mail by content: `mails`

Why: with only `gmail.read_thread`, a request to find a mail by what it says made the model treat a topic word as the sender and
invent addresses.

- `mails`: one row per mail, ⛔ not merged by recipient (similar notices of two buildings stay apart). Topic keywords are also
  searched **alone** (without identity words). Subject matches first, then newest, at most 20; the first 6 carry a 100-char
  snippet (links removed, credentials masked; mails with codes / passwords get none, codes in subjects masked); no-reply ones
  carry `report_to` (the contact stated in the mail). Full text only via `gmail.read_thread`.
- A query over 30 mails sees only the newest batch (`capped` + `note`); unread bodies are noted in `note`, ⛔ not presented as
  complete.
- `terms` optional; at least one of `topic` / `terms` / `sender`; `after` / `before` narrow by date. `candidates` (for sending)
  keeps its rules.
- Three kinds of "nothing": mailbox cannot be searched = capability failure; no hit for the given sender = `sender_miss` and
  falls back to content search; no content hit = `note` says only these words missed.
- ⛔ Not callable by group-chat models / upgrade tier / investigation tier (`coursebreak.GroupExecutor`); the send flow calls the
  inner executor from code (`code_side`). Not exposed on public MCP.
- With a sender / date given, notification `hint_ids` are not mixed in; sender only with no hit = empty, ⛔ no substituting
  others' mail of the same period.

## Addresses must come from a source (`gateway/mailguard.py`)

Before a model calls `gmail.read_thread` / `gmail.search`, code checks: an address must appear whole in this turn's prompt (the
owner's words / thread context) or in results really fetched this turn (examples in the system prompt / cards do not count).
`read_thread` without Message-ID and address, a malformed address or unknown source → not executed, told to use `gmail.search`;
a mismatching `sender` of `search` or `contact` of `read_thread` is stripped. Addresses the model filled in, echoed in results,
do not count; the upgrade tier's proxy calls pass the same gate (`mailguard.guarded`). Reads with code-pinned parameters in
notification threads skip it.

## The exit does not swallow answers

When a reply says "I'll send after you confirm" but nothing is pending, `cardconfirm.without_approval` removes only that clause
and notes nothing was sent; the fixed sentence is used only if nothing remains; if the tool-retry round creates nothing pending
(or is rate limited), the first round's findings are kept (unless the first had none and the retry found some)
(`keep_first_answer`). Replacing everything with a fixed sentence would lose the mail that was found.

## Existing options evaluated

(1) Gmail's search syntax (IMAP `X-GM-RAW`, already used); (2) a local full-text index (notmuch, GPL: syncs the whole mailbox);
(3) Gmail API (needs OAuth, dropped). No new dependency or cost with (1); app password, readonly + PEEK. Conclusion: (1) on the
existing connector — Gmail searches, code only ranks and judges.
