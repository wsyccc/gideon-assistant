# Gmail child-mail routing: school → EXS group, extracurricular courses → courses group

> Part of feature card gmail-watch; main design `docs/design/gmail-watch.md` (step 7).

Requirement: every mail about Mia's classes goes to a separate family group ("Mia courses"); school mail
(EXS / Klasso / school calendar) still goes to the "EXS" group.

## How it decides (`services/gmail_watch/watch.py`)
- Code first (`child_group_by_sender`): `[child.school]` / `[child.course]` in `config/gmail_watch.toml`, each with
  `domains` (suffix) and `addresses` (exact). The course group also has `[[child.course.platform]]`: platform domain
  + sender display name must both match (case-insensitive, whitespace-normalized). Both groups hit → school; the
  legacy top-level `[child] domains / addresses` count as school; Klasso notification mail is always school.
- Not on a list: the model (standard runner chain, default thinking tier) returns `child_group` = school / course /
  other in addition to `child_related`. `child_route`: clear school → EXS group, clear course → courses group;
  other / missing / unreadable → **Alex only** (see below). `child_related` not true and not on a list → Alex only,
  child_group ignored.
- The prompt states: ticketing / shopping / order / parking confirmations Alex placed himself are `other` even for an
  event with the child; class, registration and fee notices sent by the school / course provider stay school / course.
- EXS newsletters are mass-mailed via the school-management platform (`noreply@schoolportal.example`); the school /
  "Department, EXS" display names are listed in `[[child.school.platform]]` (domain + exact display name, same as
  courses); individual teachers are not listed and are left to the model.
- Ticketing / parking platforms (`[alex_only]`: StubHub / TicketLeader / Ticketmaster / PayByPhone): Alex only even
  if child-related, model child_group ignored (a code gate, not just the prompt); child lists take precedence.
- Routing depends only on the group; `child_related` still governs the calendar (child-related + create/high + valid
  fields) and "not muted by preferences" — child-related mail routed to Alex still writes the calendar. School
  family days (`family_cal`) apply only to mail routed to the EXS group; if the summary fails the date check
  (`_date_problems`, including year ambiguity) the model text is not passed to it (and the model's date is not used
  when the source has none).
- Body truncation (`imapfetch.clip`): at `BODY_CHARS`, back off to the previous whitespace (⛔ never leave half a
  date like "December 1"); the body carries `truncated`; truncated mail is never muted by the PayPower routine rule.
- Delivery: recipient `course` → category `gmail.course` (`config/notify.toml`, posted by Elsa, read back via
  `get_message_raw`), request_id `<rid>:course`; `group` → `gmail.child` (EXS group). Ops alert `klasso.ops` is
  unchanged and goes to Alex only.

## Off-the-shelf evaluation
- Gmail filters / labels: would modify the mailbox (this service is read-only, ⛔ no STORE) and duplicate the lists.
- Group lists + a model classification key inside the existing gmail-watch: no new network access or dependency;
  group chat_id goes through the existing category table and Elsa read-back.
Decision: build it (option 2) — just one more routing branch, reusing notify.owner_push and the runner.

## Source of truth / periodic checks
- Truth: lists in `config/gmail_watch.toml` (owner gideon-dev); group chat_id in `config/notify.toml`.
- For a newly enrolled course provider, first do a read-only IMAP FROM search to see the real sender address, then
  add it to the list (knowledge `gmail-course-mail-via-platform-sender`).

## Facts that change
- A provider's sender address may change (new scheduling platform): the model still classifies course / school,
  uncertain → Alex only; update the list when noticed.

## Agent fallback
- Model unavailable: the mail is not pushed and is retried next run. child_group missing / garbage → Alex only.

## What may change / failure handling
- Courses group changed / Elsa removed: send fails → not marked seen, resent next run; update the `gmail.course`
  chat_id.
- Verified with a real dance-studio reminder sent via the platform: replay produced exactly 1 courses-group message,
  read-back ok.

## Why uncertain mail goes to Alex, not the EXS group
Design decision: a ticket order for a family ice show was classified child_related=true, child_group=other and,
under the old "uncertain → EXS group" default, landed in the family group. Sending to Alex loses nothing, while a
wrong group disturbs Sam and other members, so the default is Alex; the EXS group only receives listed school mail or
mail the model clearly classifies as school.
