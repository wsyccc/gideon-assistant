# Correction review: check reality first, then answer

> Main page `doctor.md`; code `src/gideon/doctor/reality.py` / `restate.py`; tests `tests/test_doctor_reality.py`.

Why: corrections kept repeating what had already been said. One review answered again from the thread text only: the images in the original message were lost in parsing and
the confirm card's parameters and routing weren't read, so it produced the same draft reworded.

- Reality (`reality.gather`, pure read-only code): number of images Alex sent in the thread (`images` of `parse_message`); confirm card parameters (`feishu/pending.json`
  → the card's body in the thread → `held` in the turn ring); routing (turn ring `actions` / `path`; old turns read 「选中动作」 (selected actions) from the bot process log).
- Gaps are produced only for send-mail cards today: fewer attachments than images, not attached to the mail thread that was read, the draft still saying photos can be sent; with gaps, what was clicked out isn't the send flow.
  Gaps go verbatim into the reply and the item notes, ⛔ not relayed by a model.
- Restating (`restate.restates`): no new mailbox / link / number and mostly words the bot already said → code drops `answer` (⛔ no bouncing the model to reword),
  the reply becomes "what the original answer got right / what's missing"; neither and no code gap → bounced, in the end better to send nothing. Thresholds only in `restate.py`,
  regression samples `tests/data/doctor_restate.json`.
- Wrong again after going live (`reality.live_since`: the record had done / 「block:等实测」 before the complaint, with no failure reopen since): a done / blocked item is **reopened** and queued,
  an open one gets a note; the reply states "the fix didn't take". The prompt also lists items that went live in recent days (done ones are not in the open list).
  ⛔ Neither case counts: the faulty output was sent **before** the latest version went live (`run._bad_at` / `_live`);
  the bot already answered this turn of Alex's correctly (`reply_ok`). Both only add a note.
- Read the whole thread: mailboxes / URLs in rich text are `a` elements; `parse_message` used to take only `text` → the review saw an empty recipient,
  its own reply failed read-back and was recorded unknown, restate detection took the mailbox as new information. Now `text` / `a` / `md` / `code_block` are all taken, one paragraph per line.
- Receipts of the turn: the prompt lists "the turn after what Alex said" separately; the send flow records real capability names and receipts (`mailcompose.Env.calls`); successful Gmail receipts extract only
  "which mailbox, from where" (`store.mail_proof`), ⛔ bodies not persisted (one-time links can't all be masked). A pending confirm card is stated in the reality as "this is the draft shown to him".
- For these the turn ring also records routing / held writes per turn, and the Feishu connector's read-back gives an `images` count for messages with images.

## Existing-solution review

- Candidates: (1) only change the prompt so the model compares itself; (2) off-the-shelf text similarity (rapidfuzz / embeddings); (3) code reads state + stdlib detects restating.
- Maintenance: (3) all in the repo, only `re` / `difflib`; (2) a dependency or an extra model call, still unable to tell "reworded" from "new information".
- License: no new dependency. Security: reads only local state and logs, masked before entering prompts, no new outbound.
- Conclusion: build it — what must be compared are this repo's confirm-card / turn / backlog structures, which libraries can't read; (1) is what failed before.

## Source of truth and periodic review

State truth is still the thread, `pending.json`, bot logs and the backlog DB; no copies kept. Periodic check as in `doctor.md` (`doctor list|show`; entries have `gaps` / `restated`).

## How changing facts are derived

Gaps are read and computed every time; go-live time is derived from the backlog record, not stored separately. If a layout change makes parameters unparsable → no gap; regression samples in tests.

## Agent fallback

Reading reality and detecting restating are code, no model; what can't be read isn't mentioned. The model only adds "what the original answer got right / misses", validated as before by `run.problems`.

## Future changes / failure handling

- Gaps for other write capabilities: branch by capability in `reality.gather`, with regression tests.
- False positives (claims a missed image / thread that wasn't) or misses: change the criteria in `reality.py`; leftover items are in the backlog.

When reading a confirm card's body, buttons, validity notes and attachment preview lines aren't parameters (including 「确认发送 / 不发」, confirm send / don't, on send cards); `gmail.send` cards are recognised by Chinese field names and checked for missed images / threads like reply cards (a new-mail card saying 「接这条线程」 (continues this thread) counts as attached).
