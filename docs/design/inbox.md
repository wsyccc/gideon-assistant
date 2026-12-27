# Secretary P0 · pluggable source layer + unified message table

> Design goal: Elsa should see, almost in real time, what the owner sees: what they handle each day and their conversations.
> P0 is only "can see": messages of all sources in one table; how Elsa uses them (summaries / follow-ups / replying for them) comes later. Feature card `docs/features/inbox.md`.

## Structure

- Source registry `config/inbox.toml` (single source of truth): id / plugin / fetch mode (poll / push) / read-only or can reply / reply channel / account / scrub rules / runs_on / retention.
- Plugins `src/gideon/inbox/sources/<plugin>.py`, each with a doc `docs/design/inbox-sources/<plugin>.md`, index `inbox-sources/INDEX.md`.
  Contract in `inbox/core.py`: `MODES` / `CAN_REPLY` / `REPLY_VIA` + `poll(src, state, ctx) -> Batch(msgs, state)`; `core.validate` reconciles
  (plugin exists, fetch in MODES, access = reply needs a plugin that can reply and reply_via an allowed registered capability, `secrets` required, runs_on registered, account has an owner).
- A new source (Discord / Telegram / another mailbox): plugin + md + INDEX line + config entry; ⛔ don't change the core. Push sources call `inbox.sync.feed(source_id, msgs)` from their service (accepted only on the source's runs_on host).
- Sync `inbox/sync.py`, server cron `inbox-sync` (`services/inbox_sync/sync.py`, every 10 minutes): per source read watermark → poll → scrub / determine direction →
  write table and read back → save watermark only on success (`<state dir>/inbox/<id>.json`) → archive beyond retention. One source's failure (including watermark save) is recorded for it only, others continue;
  any failure exits 1 (visible to svchealth). Real-run logs record counts only, ⛔ no message content (cron logs are uploaded by logship); samples print only in manual drills;
  only SourceError / InboxError explanations carry the original text, other exceptions record the class name (library errors may carry unscrubbed stdout). Push sources aren't polled, but retention archiving still happens here.
- CLI: `bin/gideon-python services/inbox_sync/sync.py check|sync|recent|counts` (sync is a drill by default, `--real` writes; cron passes `--real`).

## Unified message table `gideon.inbox_msg` (migration 0030)

Columns: source, account, ext_id, thread (conversation / mail thread), direction, sender (display name / address as is), sender_actor, owner_actor, participants,
subject, body (**scrubbed copy**), attachments (metadata only: name / type / size), ref (pointer to the original), sent_at, fetched_at, archived_at.
- Dedupe: `UNIQUE (source, ext_id)` + `ON CONFLICT DO NOTHING`, the first received original stays; reruns are idempotent. Sources whose plugin declares `MUTABLE` (Klasso: preview first, then full text)
  update changed bodies to the latest, read back by md5. Read back by ext_id after writing; unreadable = `UnknownWrite`, watermark not advanced.
- Retention: beyond the source's `retain_days` (default 400) sets `archived_at`, excluded from queries by default; ⛔ no row deletion (gideon_rw has no DELETE anyway). Originals stay in each source's own storage.
- Scrubbing masks only credential kinds (`inbox/scrub.py`: secrets = labelled passwords / codes / tokens, cards = Luhn-valid card numbers), ⛔ not order / tracking numbers / amounts / names —
  those are exactly what needs following up.

## Identity: the account owner is the person

- owner_actor = `identity.account_actor(source account)` (`[[account]]` in `config/actors.toml`; account kinds include wechat / klasso / lark_bot).
- sender_actor: mail by address via `identity.mail_actor` (an alternate mailbox may be signed with someone else's name; the sending address decides: alex.alt → Alex);
  Klasso by person id (`actors.toml` kind = klasso_person); mail from the Gmail owner address also needs the `\Sent` label; in Feishu bot conversations the speaker is the actor name the bot recorded by principal.
  Display names / signatures only go into sender, ⛔ never used for judging. direction = out ⇔ sender_actor = owner_actor. Locked by `tests/test_inbox_sources.py`.

## Existing-solution review

- Candidates: (1) Matrix + mautrix bridges (Gmail / WeChat / Telegram as Matrix rooms); (2) n8n / Huginn workflows feeding a DB; (3) own plugin layer reading what services already store.
- Maintenance: (1) resident homeserver + a container per bridge; the WeChat bridge needs a protocol account / injection (large ban surface); (2) one visual flow per source, plus separate OAuth for Gmail;
  (3) a few hundred lines of Python, same repo and tests as existing services.
- License: Synapse / mautrix AGPL, n8n Sustainable Use (not OSI); own code is free.
- Security: (1)(2) hand every account credential to a new service and open new ports; (3) adds none: Gmail reuses gmail-watch's read-only IMAP and secrets table, the rest only read data already on this machine / the NAS.
- Conclusion: build it — all sources already have running services; plugins only do "read existing storage → unified table"; bridges / workflow platforms would add credentials and resident services.

## Source of truth and periodic review

- Message truth is still each source (mailbox / stored mail / deals_raw / convo_turn / Klasso conversations); the unified table is a scrubbed copy, `ref` points back.
- Source registry truth `config/inbox.toml`; account-owner truth `config/actors.toml`. Check periodically: `sync.py counts`, svchealth's inbox-sync.

## How changing facts are derived

- Watermarks per source: Gmail = UIDVALIDITY + last UID (on change backfill from backfill_days); Hotmail = stored stored_at; Feishu = source table id; Klasso = spool file mtime.
- Times are stored with time zone; Klasso createDate without zone is UTC.

## Agent fallback

- P0 uses no model: reading, dedupe, scrubbing and identification are all code, nothing to guess. A plugin read failure → recorded this round, reread from the old watermark next round,
  repeated failures surface via svchealth (exit 1); ⛔ never have a model guess message content. Elsa goes through runner only when judging on this table (later work).

## Future changes / failure handling

- New sources are plug-and-play; for reply-capable sources, replies always go through registered capabilities (show Alex the draft, send only on confirm); the table itself ⛔ never sends.
- Hotmail stored mail rotates at most 500: inbox-sync runs every 10 minutes, far faster; what is missed after a long stop isn't in deals storage either, backfill needs direct IMAP (separate item).
- When Sam's accounts are added, register their [[account]]; the owner is then Sam.
