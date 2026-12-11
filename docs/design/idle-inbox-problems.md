# Idle conversation reading: system-problem cards (Muse didn't reply in format)

> Details for step 5 of the main design `idle-buyers.md`. Principle: **better one extra card than a silently lost buyer message.**

## Classification and throttling

- Any recognized buyer block = the connection works -> `format`.
- `connector` ("connect Messenger", one card per 24 hours) only for **a single can't-connect sentence**: `_CONNECTOR` matches and every word of the reply is in the
  `_CONNECTOR_VOCAB` vocabulary (taken from real replies). Any word outside it (names, numbers, offer, field keys, …)
  -> `format`, and every distinct raw text is sent (deduplicated by raw-text signature). If Muse changes wording, the cost is only an extra card.
- The **structure must also be a plain statement** (the vocabulary alone only checks words: in `Messenger is not connected. Buyer: "I need it now."` every word is in the list):
  character whitelist `_PLAIN_CHAR` (letters / whitespace / underscore / `. , ;` / dashes; apostrophes only between letters; colons only at line end, as real replies end with
  `check:` followed by a newline and the connector name); quotes, question marks, parentheses, `>`, mid-sentence colons, full-width colons -> `format`; `buyer(s)` may only be followed by
  inbox / conversation(s) / message(s) or end the sentence (`_BUYER_LEADS`); followed by a dash or another word = looks like introducing buyer speech -> `format`.
- Remaining edge: buyer speech made entirely of vocabulary words and restated without punctuation (e.g. "I need it now.") still can't be told apart; the smaller the vocabulary the safer; extending it needs tests.

## Pending queue (`inbox_problem` in the state file `idle-buyers.json`)

- Enqueue before sending; **enqueueing and every dequeue save immediately** (tick passes `persist`), so a crash midway loses nothing; dequeued and recorded as reported only once sent.
- Over `PROBLEM_QUEUE`: the oldest entries whose full text is archived (with a request id) move into `dropped` batches; unarchived raw text exists only in the queue and stays.
- Backlog first: one "backlog" card per batch listing request ids (<= `PROBLEM_DROPPED_SHOW` entries); a batch is dequeued once its card is sent; batches already sent (`tried`) are frozen,
  later entries start a new batch, and idempotency keys stay unchanged. (Known follow-up: save after marking tried, before sending.)

## Request ids on cards must really be retrievable

- Replies completed directly = the `muse.chat` request id (archived and read back by the executor).
- Replies completed via `peek`: peek bypasses the executor and the original rid row holds the incomplete reply (`UNIQUE (request_id, role)` prevents a second row) -> archive with
  `musechat.archive_peek` under the peek request id `<original rid>-pkN` (role=muse, status=done, meta.peek_of = original rid); it counts only if the read-back text matches;
  if not archived, don't process this time; peek and archive again next round (give up after `INBOX_WAIT`, `last_ok` doesn't advance, ask again later).
- Wiring without archiving (`Deps.archive=None`): the card says "full text couldn't be archived", never claiming it can be looked up.

## Facts that change / what to do on errors

- Vocabulary and limits live only in code (`buyers.py`). If Muse's connector wording changes -> check the raw text in `gideon.muse_turn` first, then extend the vocabulary (with tests).
- On a backlog card: look up full texts in `gideon.muse_turn` by request id.

## Batches and since

- At most `INBOX_BATCH`=8 items per question (`inbox_prompt` itself never truncates; batch selection happens only in `inbox_batch`). Selection: least recently asked first
  (`item_tried`, recorded when asked regardless of outcome; never-asked items use first sight, 1 µs earlier than items asked at the same moment = FIFO: neither a batch that never replies in format
  nor new listings every round can starve others), then earliest since.
- Each item has its own since (state file `item_since[item id]`, UTC); success advances only **items asked this time**; pending records `items`, and peek read-backs advance only that batch;
  old-version pending without items -> nothing advances (never guessed from current listings); next round re-asks from each since, duplicates deduplicated by signature.
- On first sight an item's since is pinned to the earlier of "24 hours ago" and `last_ok` (never slid to now each round: items not in the batch would miss the gap);
  migrating old state (`last_ok` but no `item_since`) looks back the earlier of `INBOX_LEGACY_SINCE`=30 days and `last_ok` (old code may not have asked item 9 onward for days).
  A batch is asked from its earliest since. `last_ok` records only the last successful read and is no longer a bound for all items (the old version listed only 8 items yet advanced globally, losing item 9 onward forever).
