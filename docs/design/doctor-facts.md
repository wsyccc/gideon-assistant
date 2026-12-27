# Doctor review: send/receive facts, no asking for redos, corrections

> Main page `doctor.md`; code `src/gideon/doctor/facts.py` / `advice.py` / `say.py`; tests `tests/test_doctor_facts.py`.

## Why

A doctor session told the asker, in the original thread, to resend their message somewhere else, a path that had not been
checked. The follow-up review then inferred the receiving bot from indirect clues (a log line without a `[system]` marker, the
card being sent by the system bot) and got that wrong too. Both times "who received it" was guessed.

## Send/receive facts (assembled by code; the model does not guess)

`facts.collect` assembles a read-only snapshot, put in the scheduled review prompt (section 【收发事实】, "send/receive facts") and
printed in a session with `doctor facts --mid <the asker's message>`:

- which bot received it + evidence; all thread messages (time, sender, which bot received / replied, image count, attachment
  placeholders);
- the bot processes' log lines for them; this message's processing record (route, calls, receipt summary);
- both bots' pending records (including handled state), executor receipts (opened read-only), existing doctor tickets in the thread;
- code cross-check: a resale message with images that did not actually take the resale route → stated as "resale route missed".

The receiver is decided by the first tier that yields a result: marked listener logs (`feishu-bot[<bot>]: <mid> → …`;
`ignored-group` does not count) → each bot's `seen.json` → the pending record's `src` → only one app can read it (the other
returns `230002`; not used for group messages: someone was @-ed / it was read as a group). Else 「判不出」 ("cannot tell").
**⛔ Never infer backwards from who sent the reply / confirm card.** Group items (visible to everyone) carry no processing
record, pending params or receipts. Bot log "selected action" lines carry the `[<bot>]` marker (old logs do not; both parse).

## ⛔ Asking people to redo

The root cause is model judgement (replies say "preliminary"), and code cannot verify "resend elsewhere / try again":

- `advice.drop_redo` drops such sentences (answer / analysis; right / missing items dropped whole); the prompt also says to
  give only the stopgap and the ticket;
- a family member's corrected answer containing this is rejected; after a new release it does not say "you can try again"
  either, it says 「还没核实」 ("not verified yet");
- negations and statements ("don't resend yet", "the bot resent it once") do not count.

## Posting and correcting in a session

A doctor session / main-session review ⛔ never writes its own Feishu scripts, only:

```
doctor facts --mid <the asker's message>
doctor post  --mid <the asker's message> --text '…' [--corrects <that 🩺 message>] [--real]
```

(Both are the `doctor` subcommand of `bin/gideon-dev`.)

- Runs on the bot machine (server); elsewhere the state is unreadable. Replies in the original thread via the bot that received
  the message; undeterminable → refused (give `--bot`; when it can be determined ⛔ no other bot).
- **When a review overturns a doctor conclusion, post a 「🩺 纠错更正」 (doctor correction) in the thread at once with `--corrects`**;
  only 🩺 messages of that thread can be corrected. Check `facts` first to confirm it really was wrong.
- The same text is sent once (`<state dir>/doctor/posts.json`: sending → sent / unknown, ⛔ no resend; an explicit API refusal is
  failed and can be rerun), read back after sending; without `--real` it only prints.
- Triggered only by hand in a session, no new external message source, ⛔ no message gets handled twice.

No graph: facts are one read, posting is one write + readback; the `CaseFlow` graph is unchanged.

## Existing options evaluated

(1) just tell doctor to "check who received it first"; (2) a log search system (Loki etc.); (3) code reading this repo's state
files + logs + the Feishu API. (3) is maintained in-repo, reuses the connector, turn ring and executor DB, standard library only;
(2) is one more service and still cannot read pending records and receipts; (1) is what just failed. Security: read-only local
state; `run.safe` masking before prompts / replies; executor DB opened read-only. Conclusion: in-house.

## Truth, derivation, fallback

- Truth stays in the Feishu thread, bot state dirs, pm2 logs and executor DB; neither this page nor `facts` keeps copies.
  Read and computed live. Logs rotate and `seen.json` is capped: old events fall back to "only one app can read it", then
  "cannot tell". Limits (counts / lengths) only in `facts.py`.
- Facts, receiver and redo removal are all code; unreadable items are written as unreadable, ⛔ not filled in by the model. The
  model only judges the root cause, and its output still passes `run.problems`.

## What may change / what to do on errors

- Another bot app: add it to `facts.BOTS` / `BOT_NAMES`.
- Redo phrasing missed or over-removed: change `advice.py`, add the sentence to the two sample sets in the tests.
- Send state unknown: look in the thread, ⛔ no resend.
