# Replying from a thread: "reply for me / pick X"

Sending itself (confirmation gate, idempotency, read-back) is in `gmail-reply.md`; this page covers how Elsa, in a
Gmail notification card's thread, finds the original mail, drafts and parks the reply. Code:
`services/feishu_bot/mailreply.py`, `src/gideon/connectors/gmail.py::read_thread`.

Requirement: Elsa should find the mail in Gmail, reply to it and send it as Alex instructs.
Motivating case: on a card "teacher confirms Mia's makeup lesson time", Alex said in the thread (Chinese) "I pick
Dec 6 at 2:15 pm, reply for me in my usual tone". Elsa first asked for the address, then said "Gmail is not
connected this session", and nothing was sent. Root causes: the card body had been rewritten by the model without
the sender address; Elsa could not read Gmail threads; the reply tool was available but unused. All fixes are in
code:

1. **Cards record the original mail**: gmail-watch / convo-cal pushes carry a `mail` arg (sender address / name /
   Message-ID / subject); `notify.owner_push` filters it via `notifyfeishu.parse_mail` into
   `notify_ctx[root message].mail`. ⛔ Never rely on body text; only old cards without `mail` fall back to the
   "<address>" in the body, and only mail received before the card was pushed (`ts` → `gmail.read_thread before=`)
   counts, ⛔ so a later new thread from the same person is not picked.
2. **Code detects intent** (`mailreply.intent`): the thread root is a registered notification, the speaker is Alex,
   and the sentence matches "reply for me / reply to her / reply / I pick / pick #X / let's go with …" → reply mode.
   Status questions ("did you reply?") do not count; Sam does not trigger it (only Alex can send). Sentences are split (commas / periods / "but" …, full-width punctuation included); any sentence that
   clearly asks for a reply counts. Words containing 回 ("reply") that mean something else (answer / go home / later / come back / return to,
   `NON_REPLY_RE`; ⛔ not 回收 "recycle", which would eat 回收到 "received") are removed first; a sentence that negates reply / pick ("don't
   reply for me", "I'll reply myself", "don't pick that", `NEG_REPLY_RE`) does not count — otherwise it forces a
   draft that ends in "no draft".
3. **Code pre-reads** via the read-only executor capability `gmail.read_thread` (by `mail.message_id` + sender
   address; without a Message-ID, this person's latest mail before the card): the whole Gmail thread (X-GM-THRID,
   received + sent, quotes stripped, HTML to text, mail > 3 MB headers only) + Alex's last 3 replies to this person
   from Sent (TO is a substring match, full addresses verified).
   Reply target = the latest mail from the notified sender at or before the anchor (the notified mail; without a
   Message-ID, this person's latest before `before`) — later replies by others in a multi-party thread do not change
   it. The thread window ends at the anchor (latest `THREAD_MAX` at or before it); newer mail in the thread is listed
   separately as `later` (≤ `LATER_MAX`), and the prompt only notes "still reply to the notified mail; tell Alex if
   things changed", ⛔ never switching target.
   **Completeness**: target body unread (> 3 MB headers only, no text part / unparsable / FETCH without body), still
   too long after re-reading with `TARGET_CHARS`, or no mail from this person at or before the anchor →
   `complete=false` + `incomplete` reason. Message-ID and address both given but that mail is from someone else →
   `found=false` (mismatch, ⛔ never silently fall back to an older mail). `mailreply.prefetch` accepts only
   `complete is True`; otherwise it is handled as a read failure (reason in the prompt, ⛔ no draft, parking refused).
   Prompt block: original mail, thread, Alex's past replies (for tone), call `gmail__send_reply(to, in_reply_to)`
   without subject, ⛔ never ask for the address. Read failure / not found → the prompt states the Gmail read step
   failed with the reason, ⛔ no draft (without the original, "pick the second" would be invented); if the model
   calls the reply tool anyway → `ConfirmGate` refuses (`mailreply.REFUSE`); when the model is busy, code replies
   with `read_fail_text` (which step failed + no mail was sent).
4. **Code pins args**: `ConfirmGate(fill={gmail.send_reply: {to, in_reply_to}})` — recipient / in_reply_to from the
   model are overridden by code and subject is dropped (stay in the thread); the model only writes the body. Then
   `pin_thread`, park, and show Alex the full text as before.
5. **Exit gate**: model did not park a reply → bounce once with a system hint (round 2 only accepts the reply; other
   writes parked in round 1 are kept, duplicates proposed in round 2 are not parked again, so nothing runs twice;
   writes parked in round 2 before an LLMUnavailable are still filtered via try/finally). Still nothing → fallback
   draft (see 8); still nothing → replaced by a code-written factual note (no draft, no mail sent, whether the
   original was read). ⛔ Never relay the model's own sentence (it may ask for the address, claim Gmail is not
   connected, or claim it drafted).
6. **After confirmation**: Alex must still reply "do it" or press the card button (⛔ "reply for me" is not
   confirmation — he has not seen the draft; "never send unconfirmed" stands). After sending, a plain-language line
   (`mailreply.sent_line`): to whom, and whether it was read back in Gmail Sent; unknown says so, ⛔ no resend, check
   Sent.
7. **Settled time**: if Alex picks one of the other party's proposed options in the reply, both sides agreed; on its
   next run convo-cal reads the sent reply, writes the family calendar as "proposed by them, accepted by us" and
   notifies the courses group (convo-cal's same-day dedup recognizes an existing session).
8. **Model busy** (HTTP 503, `LLMUnavailable`): the Feishu fallback `fallback.cloud_answer` is text-only without
   tools and would just say "the reply tool is unavailable". In reply mode it uses `mailreply.draft_body` instead:
   the runner (codex → claude; default chain if still no draft after the bounce) returns only `{"body": …}`; code
   validates it (non-empty, ≤ 1500, no Chinese, has Latin letters) and parks it via `ConfirmGate`; invalid / all
   failed → say honestly no draft was produced (agent use `elsa-mail-draft`).

## Off-the-shelf evaluation

- Gmail API `users.threads.get` needs a verified OAuth app (rejected); himalaya / getmail add a dependency.
- Decision: stdlib `imaplib` + Gmail's `X-GM-THRID`, the same reading approach as `gmail.send_reply` / convo-cal;
  reuses `gmail.app_password`, IMAP always readonly + PEEK, no third-party egress; Alex only.

## Source of truth / periodic checks

- Truth for the original / thread = Gmail (All Mail, Sent); `notify_ctx.mail` is only a pointer (Message-ID), read
  fresh each time.

## Facts that change

- Which mail: find the thread by the card's Message-ID and take the other party's latest mail at or before the
  anchor (later mail is only flagged); recipient = their address. Always looked up, never remembered by the model.

## Agent fallback

- The model only writes the body; intent, finding the original, recipient / target, parking and confirmation are all
  code. Model (including fallback drafting) fails entirely = no draft = nothing sent, code says so plainly.

## What may change / failure handling

- Card without `mail` (old card / other source) → fall back to "<address>" in the body; neither → not reply mode,
  handled as a normal thread.
- Alex uses a phrasing the regex misses → the model still has the gmail tool (no pre-read block in the prompt); add
  the phrasing to `mailreply.INTENT_RE` + a test.

## Tests

- `tests/test_gmail_thread.py`, `services/feishu_bot/test_mailreply.py` (including a replay of the motivating case
  and the model-503 fallback).
