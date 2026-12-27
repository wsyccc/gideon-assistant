# Identity follows the account

Belongs to the `executor` card (`src/gideon/core/identity.py`) and the `registry` card (`config/actors.toml
[[account]]`); wired into `gmail-watch`.

## Why
Design decision: a mailbox belongs to a person regardless of the name used in it. Alex sometimes uses Sam's name
(e.g. for an employer-linked discount), but mail to his address is his.
- On an alternate mailbox, a retailer addressed him as "Hello Sam Lee" / "Hi Sam" and he signed as Sam Lee; the deals
  mail judge wrote "ask Sam Lee to rate the last request" and doubted Alex could get the offer.
- An e-signature request `To: Sam Lee <alex@example.com>`, "Hello Sam Lee," (Alex signed it himself minutes later)
  was pushed by gmail-watch as "Sam Lee needs to sign".
Root cause: people in mail were identified by how they were addressed; a salutation matching the actor alias "Sam"
became Sam.

## Rules (code)
- Registry: `[[account]]` in `config/actors.toml` (kind = "email", id = address, actor, names = names this account
  has actually used publicly — only names really seen). `config.py` validates: actor registered, kind valid, one owner
  per address (case-insensitive), address looks like an email, names is a non-empty string array.
- `identity.mail_actor(reg, address, display_name)`: address only; display name / signature ⛔ never decide; not
  registered → None (⛔ no guessing by name).
- `identity.mailbox(reg, address)` → owner, all of their registered addresses, this mailbox's names.
- `identity.addressed_names(box, body, To [(display, addr)…], sender, all To addrs)`: which registered names this mail
  **uses to address the recipient**. Only the display name of our address in To and the salutation at the start
  (Hello / Hi / Dear / Good morning + 1–3 words + comma etc.) count; matching the full name or first name → both
  count. "Start" = the first 500 chars of the body (⛔ subject not included) before the first quote / forward marker
  (On … wrote:, leading >, Original / Forwarded message, Apple "Begin forwarded message:", a From… header block with
  Sent / Date within a few lines); a row of dashes is not a quote marker.
  Mere mentions ("patient Sam Lee"), two-person salutations ("Dear Sam and Alex,"), addressing someone else ("Hi
  Jordan,") and salutations inside quotes do not count — Sam's real business is not rewritten.
  Forms that also appear in the sender's (non-owner) or another To entry's display name are ambiguous: To "Sam Lee",
  sender "Sam Li" → only the full name is recognized and replaced; only "Hi Sam," with a clash → that registered
  name is not recognized, others still are. Our address only in Cc / Bcc (not in To) → the salutation addresses the
  To people, not recognized.
  Known limit: HTML `<blockquote>` has no boundary after text conversion; if a quote has no "On … wrote:" line, its
  salutation is taken as this mail's.
- `identity.as_owner`: in model text, the recognized names are replaced as whole words with the owner name
  (Samsung untouched, longest first, single pass — inserted owner names are not re-matched; email addresses (local
  part per RFC atext) and http / www / mailto links are untouched; a link ends at whitespace or full-width
  punctuation, CJK in a path counts as link).
  `identity.owner_line`: one line for the model, "the receiving mailbox X belongs to Alex"; only when the mail
  actually addresses a registered name is "being called 'Sam Lee' in the mail is also him" added (otherwise omitted,
  so a real Sam mention is not turned into Alex).

## Inventory (code that identified people by signature / salutation)
| Point | Before | Action |
| --- | --- | --- |
| gmail-watch own addresses `self_addrs` | `imapfetch.USER` + `[self].addresses` | Read the account registry (all addresses of the same owner; `[self]` merged in, ⛔ no second registry) |
| Recipient in gmail-watch summaries | Prompt only said Alex is the owner, Sam the spouse | Prompt gets `owner_line`; `owner_fix` rewrites title / summary / key / todo (not calendar fields: calendar writes are keyed by title and a rename across retries would duplicate) |
| deals mail judge `deals_watch/mailjudge.py` | Did not say whose mailbox | Separate task (gideon-deals) |
| deals live search `deals_kb/live.py::hotmail` | Dropped mail whose sender **display name** contained a family name | Separate task (gideon-deals): by address |
| convo-cal own addresses `SELF_EMAILS` | Hard-coded Gmail only (by address) | Separate task (gideon-calendar): read `addresses_of` |
| convo-cal Klasso own side / `mine` / Gmail reply thread reading | Already by person id / address | Unchanged |
| Speaker `actor_for_principal` | Authenticated principal only | Unchanged |
| Family-name scrubbing in deals queries, cloud redaction, idle leak check, face recognition | Privacy / faces, not identity | Unchanged |

## Read-only family members

`can_invoke=false` with `profile`: denied by default, only entry points that pass `readonly_ok` accept them; the executor hard-blocks by list and never replays receipts (`family-readonly.md`).

## Off-the-shelf evaluation
- Options: ① special-case "Sam Lee = Alex" at each call site; ② a general contacts store (vCard / Google Contacts) as
  identity source; ③ an account table in actors.toml + small identity helpers.
- ① scattered, the next source misses it; ② needs an external service and an extra credential, and contacts do not
  model "who uses whose name"; ③ one registry in the repo, locked by tests. No third-party dependency.
- Decision: ③ — a few dozen lines reusing actors.toml and `core/identity.py`.

## Source of truth / periodic checks
- Account → person lives only in `config/actors.toml [[account]]`; add new personal addresses / newly seen names
  (only names actually seen).
- If gmail-watch pushes still say "ask Sam to …", a new form of address is unregistered or a salutation format is
  missed: extend names / `GREETING_RE`.

## Facts that change
- Computed per mail: receiving mailbox → owner; this mail's To display name and salutation → the addressed names.
  No state; registry changes apply from the next mail (read once per process).

## Agent fallback
- Identity is all code; the model only writes the summary. If the model still writes the alias for the recipient →
  `as_owner` replaces it; generic terms like "recipient" are left alone.
- The registry is read via `config.load_people` (only actors.toml, so errors elsewhere do not break identity);
  unreadable → owner unknown: own addresses = only the watched account, no renaming, no prompt line (still pushed,
  no mail lost).

## What may change / failure handling
- Possible mis-rewrite: mail really about Sam sent to Alex's mailbox and opening with "Hi Sam" becomes Alex — by the
  rule "my mailbox means me". If that happens, allowlist those senders or adjust the rule;
  `test_sam_mentioned_but_not_addressed_is_left_alone` is the floor.
- A future unified message table's identity mapping should use `mailbox` / `mail_actor` directly.
