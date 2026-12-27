# Plugin hotmail (source hotmail-alt)

- Code `src/gideon/inbox/sources/hotmail.py`; reuses the deals mail store `<state dir>/<opts.store>` (`deals/hotmail-alt.mails.json`,
  written by deals-watch over read-only OAuth IMAP, `services/deals_watch/hotmail.py::store_put`, at most 500, newest first). Reads the file only, ⛔ never changes it.
- Store user ≠ source account → `SourceError`; file missing → `SourceError` (deals-watch didn't run); opts.store must be a path relative to the state dir.
- Watermark `{seen: [store ids…]}`: reads ids not yet seen, keeps only those still in the store (≤ 500); ⛔ never compares stored_at wall clock (a clock step back would skip new mail forever).
  The store rotates at 500 mails (about 10 days), inbox-sync runs every 10 minutes, far faster; what rotated out before the first run can't be recovered (see "may change" in inbox.md).
- One mail: ext_id = store id (Message-ID); the store has no To / References, so thread is by subject (strip Re: / Fwd: / 回复:, lowercase)
  — e.g. all "Re: … Order <number>" replies group into one; body = store text (the compact body cleaned by deals);
  ref = `{store, id}` (⛔ no web-view link: it may carry signatures / tokens); participants = sender address + this account.
- Identity (acceptance item 3, locked by this case in tests): Alex used Sam's employee discount and the retailer addressed the mail "Hello Sam Lee" —
  owner_actor by account = alex, ⛔ never Sam by signature; mail Alex sent from alex.alt himself (display name Sam Lee) has sender_actor = alex, direction out.
- Read-only: there is no Hotmail reply capability, `CAN_REPLY = False`.
